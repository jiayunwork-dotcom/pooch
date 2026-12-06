# Copyright (c) 2018 The Pooch Developers.
# Distributed under the terms of the BSD 3-Clause License.
# SPDX-License-Identifier: BSD-3-Clause
#
# This code is part of the Fatiando a Terra project (https://www.fatiando.org)
#
# pylint: disable=line-too-long
"""
Post-processing hooks
"""
import abc
import os
import re
import json
import uuid
import hashlib
import tempfile
import bz2
import gzip
import lzma
import shutil
from contextlib import contextmanager
from zipfile import ZipFile
from tarfile import TarFile

from .utils import get_logger
from .hashes import file_hash


# A valid member digest is a 64 character lowercase hexadecimal SHA-256 digest.
_VERIFIED_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
# A registry SHA-256 entry (with or without the ``sha256:`` prefix) is allowed
# to use uppercase hexadecimal digits as well since Pooch compares hashes
# case-insensitively.
_REGISTRY_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _validate_verified_manifest(manifest):
    """
    Validate the ``verified_members`` mapping.

    The mapping must be a non-empty dictionary whose keys are archive member
    paths using ``"/"`` separators (each segment non-empty and neither ``"."``
    nor ``".."``, with no backslashes) and whose values are 64 character
    lowercase hexadecimal SHA-256 digests.

    Raises
    ------
    ValueError
        If the manifest does not conform to the required format.

    """
    if not isinstance(manifest, dict) or len(manifest) == 0:
        raise ValueError(
            "verified_members must be a non-empty dictionary mapping archive "
            "member paths to their expected SHA-256 hex digests."
        )
    for member, digest in manifest.items():
        if not isinstance(member, str):
            raise ValueError(
                f"Invalid verified_members key {member!r}: archive member paths "
                "must be strings."
            )
        if "\\" in member:
            raise ValueError(
                f"Invalid archive member path {member!r}: paths must use '/' as "
                "the separator and must not contain backslashes."
            )
        for segment in member.split("/"):
            if segment == "" or segment == "." or segment == "..":
                raise ValueError(
                    f"Invalid archive member path {member!r}: each '/' separated "
                    "segment must be non-empty and cannot be '.' or '..'."
                )
        if not isinstance(digest, str) or _VERIFIED_DIGEST_RE.fullmatch(digest) is None:
            raise ValueError(
                f"Invalid SHA-256 digest for member {member!r}: expected a 64 "
                "character lowercase hexadecimal string."
            )


def _validate_registry_sha256(known_hash):
    """
    Validate that a registry hash entry is a SHA-256 hash.

    The hash may be given as a bare 64 character hex digest or with an
    ``sha256:`` (case insensitive) algorithm prefix.

    Raises
    ------
    ValueError
        If the entry is not a well-formed SHA-256 hash.

    """
    if not isinstance(known_hash, str) or not known_hash:
        raise ValueError(
            "The registry entry for the archive fetched with "
            "``verified_members`` must be a SHA-256 hash: a 64 character hex "
            "digest, optionally prefixed with 'sha256:'."
        )
    if ":" in known_hash:
        algorithm, digest = known_hash.split(":", 1)
        if (
            algorithm.lower() != "sha256"
            or _REGISTRY_SHA256_RE.fullmatch(digest) is None
        ):
            raise ValueError(
                f"Registry hash {known_hash!r} is not a SHA-256 hash. The "
                "``verified_members`` processor requires the archive registry "
                "entry to use SHA-256, optionally with a 'sha256:' prefix."
            )
    elif _REGISTRY_SHA256_RE.fullmatch(known_hash) is None:
        raise ValueError(
            f"Registry hash {known_hash!r} is not a 64 character SHA-256 hex "
            "digest. The ``verified_members`` processor requires the archive "
            "registry entry to use SHA-256, optionally with a 'sha256:' prefix."
        )


def _manifest_identity(manifest):
    """
    Return a stable identifier for a member manifest.

    The identity is independent of the insertion order of the dictionary and
    is derived from the exact member path/digest pairs.
    """
    canonical = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@contextmanager
def _cross_process_lock(lock_path):
    """
    Serialize access to a cache resource across processes and threads.

    Uses an exclusive advisory lock on a lock file. The lock file is created
    inside the cache and is never removed so that all processes agree on the
    same lock path.
    """
    lock_dir = os.path.dirname(lock_path)
    if lock_dir:
        os.makedirs(lock_dir, exist_ok=True)
    handle = open(lock_path, "w")  # pylint: disable=consider-using-with
    try:
        if os.name == "nt":
            import msvcrt  # pylint: disable=import-outside-toplevel

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl  # pylint: disable=import-outside-toplevel

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


class ExtractorProcessor(abc.ABC):  # pylint: disable=too-few-public-methods
    """
    Abstract base class for extractions from compressed archives.

    Subclasses can be used with :meth:`pooch.Pooch.fetch` and
    :func:`pooch.retrieve` to unzip a downloaded data file into a folder in the
    local data store. :meth:`~pooch.Pooch.fetch` will return a list with the
    names of the extracted files instead of the archive.

    Parameters
    ----------
    members : list or None
        If None, will unpack all files in the archive. Otherwise, *members*
        must be a list of file names to unpack from the archive. Only these
        files will be unpacked.
    extract_dir : str or None
        If None, files will be unpacked to the default location (a folder in
        the same location as the downloaded zip file, with a suffix added).
        Otherwise, files will be unpacked to ``extract_dir``, which is
        interpreted as a *relative path* (relative to the cache location
        provided by :func:`pooch.retrieve` or :meth:`pooch.Pooch.fetch`).
    verified_members : dict or None
        If not None, a dictionary mapping exact archive member paths to the
        expected lowercase 64 character hexadecimal SHA-256 digest of each
        member. When enabled, *members* and *extract_dir* must both be None
        and the registry entry of the archive must be a SHA-256 hash. The
        processor keeps a content-verified copy of the complete member set in
        a location keyed by the file name, archive format, archive digest and
        member manifest. Every fetch re-checks the digest of each delivered
        member on disk and only returns the stable set of absolute paths when
        all members are correct; otherwise the archive is obtained and
        verified again and the whole set is re-extracted. If None (the
        default), the legacy unpacking behaviour is used unchanged.

    """

    #: Archive format name used as part of the verified-set cache identity.
    archive_format = None

    def __init__(self, members=None, extract_dir=None, verified_members=None):
        self.members = members
        self.extract_dir = extract_dir
        self.verified_members = verified_members

    @property
    @abc.abstractmethod
    def suffix(self):
        """
        String appended to unpacked archive folder name.
        Only used if extract_dir is None.
        MUST BE IMPLEMENTED BY CHILD CLASSES.
        """

    @abc.abstractmethod
    def _all_members(self, fname):
        """
        Return all the members in the archive.
        MUST BE IMPLEMENTED BY CHILD CLASSES.
        """

    @abc.abstractmethod
    def _extract_file(self, fname, extract_dir):
        """
        This method receives an argument for the archive to extract and the
        destination path.
        MUST BE IMPLEMENTED BY CHILD CLASSES.
        """

    def __call__(self, fname, action, pooch):
        """
        Extract all files from the given archive.

        Parameters
        ----------
        fname : str
            Full path of the zipped file in local storage.
        action : str
            Indicates what action was taken by :meth:`pooch.Pooch.fetch` or
            :func:`pooch.retrieve`:

            * ``"download"``: File didn't exist locally and was downloaded
            * ``"update"``: Local file was outdated and was re-download
            * ``"fetch"``: File exists and is updated so it wasn't downloaded

        pooch : :class:`pooch.Pooch`
            The instance of :class:`pooch.Pooch` that is calling this.

        Returns
        -------
        fnames : list of str
            A list of the full path to all files in the extracted archive.

        """
        if self.verified_members is not None:
            return self._call_verified(fname, pooch)

        if self.extract_dir is None:
            self.extract_dir = fname + self.suffix
        else:
            archive_dir = fname.rsplit(os.path.sep, maxsplit=1)[0]
            self.extract_dir = os.path.join(archive_dir, self.extract_dir)
        # Get a list of everyone who is supposed to be in the unpacked folder
        # so we can check if they are all there or if we need to extract new
        # files.
        if self.members is None or not self.members:
            members = self._all_members(fname)
        else:
            members = self.members
        if (
            (action in ("update", "download"))
            or (not os.path.exists(self.extract_dir))
            or not all(
                os.path.exists(os.path.join(self.extract_dir, m)) for m in members
            )
        ):
            # Make sure that the folder with the extracted files exists
            os.makedirs(self.extract_dir, exist_ok=True)
            self._extract_file(fname, self.extract_dir)

        # Get a list of all file names (including subdirectories) in our folder
        # of unzipped files, filtered by the given members list
        fnames = []
        for path, _, files in os.walk(self.extract_dir):
            for filename in files:
                relpath = os.path.normpath(
                    os.path.join(os.path.relpath(path, self.extract_dir), filename)
                )
                if self.members is None or any(
                    relpath.startswith(os.path.normpath(m)) for m in self.members
                ):
                    fnames.append(os.path.join(path, filename))

        return fnames

    # ------------------------------------------------------------------
    # Verified members mode (``verified_members`` is not None)
    # ------------------------------------------------------------------

    def _check_verified_config(self):
        """Validate the processor configuration for verified members mode."""
        _validate_verified_manifest(self.verified_members)
        if self.members is not None or self.extract_dir is not None:
            raise ValueError(
                "The 'verified_members' option cannot be combined with 'members' "
                "or 'extract_dir': when verified_members is set, both members "
                "and extract_dir must be None so that the verified cache layout "
                "is used."
            )
        if self.archive_format is None:  # pragma: no cover - defensive
            raise ValueError(
                "Verified members are only supported by pooch.Unzip and pooch.Untar."
            )

    def _verified_root(self, archive_full_path):
        """Root directory for all verified sets derived from one archive."""
        return os.path.abspath(str(archive_full_path) + ".verified")

    def _delivery_dir(self, root, archive_digest, manifest_id):
        """Directory holding one complete verified member set."""
        return os.path.join(root, self.archive_format, archive_digest, manifest_id)

    def _set_is_complete(self, delivery_dir, manifest):
        """
        Check that every manifest member exists as a regular file on disk and
        its SHA-256 digest matches the manifest.
        """
        for member, expected_digest in manifest.items():
            member_path = os.path.join(delivery_dir, *member.split("/"))
            if not os.path.isfile(member_path):
                return False
            if file_hash(member_path, alg="sha256") != expected_digest:
                return False
        return True

    def _delivery_paths(self, delivery_dir, manifest):
        """Return the absolute paths of the members sorted by member name."""
        return [
            os.path.abspath(os.path.join(delivery_dir, *member.split("/")))
            for member in sorted(manifest)
        ]

    def _find_complete_delivery(self, root, manifest_id, manifest, preferred_digest):
        """
        Find a complete verified set for the given manifest.

        If *preferred_digest* is given, only the set keyed by that archive
        digest is considered. Otherwise (the archive is unavailable), all
        archive-digest directories for the manifest are scanned in a
        deterministic order and the first complete set is returned.
        """
        format_root = os.path.join(root, self.archive_format)
        if not os.path.isdir(format_root):
            return None
        if preferred_digest is not None:
            candidate = os.path.join(format_root, preferred_digest, manifest_id)
            if os.path.isdir(candidate) and self._set_is_complete(candidate, manifest):
                return candidate
            return None
        candidates = []
        for archive_digest in sorted(os.listdir(format_root)):
            candidate = os.path.join(format_root, archive_digest, manifest_id)
            if os.path.isdir(candidate) and self._set_is_complete(candidate, manifest):
                candidates.append(candidate)
        return candidates[0] if candidates else None

    def _ensure_archive(
        self, pooch, fname, full_path, known_hash, downloader=None, progressbar=False
    ):
        """
        Obtain and hash-verify the archive using the standard Pooch fetch
        rules (same logic as :meth:`pooch.Pooch.fetch`).
        """
        # Imported lazily to avoid an import cycle between core and processors.
        from .core import download_action, stream_download  # pylint: disable=C0415
        from .downloaders import choose_downloader  # pylint: disable=C0415
        from .utils import make_local_storage  # pylint: disable=C0415

        url = pooch.get_url(fname)
        action, verb = download_action(full_path, known_hash)

        if action == "update" and not pooch.allow_updates:
            raise ValueError(
                f"{fname} needs to update {full_path} but updates are disallowed."
            )

        if action in ("download", "update"):
            make_local_storage(str(pooch.abspath))
            get_logger().info(
                "%s file '%s' from '%s' to '%s'.",
                verb,
                fname,
                url,
                str(pooch.abspath),
            )
            if downloader is None:
                downloader = choose_downloader(url, progressbar=progressbar)
            stream_download(
                url,
                full_path,
                known_hash,
                downloader,
                pooch=pooch,
                retry_if_failed=pooch.retry_if_failed,
            )

    def _resolve_verified_members(self, archive, manifest):
        """
        Map each manifest member to its unique archive entry.

        Matching is by exact full member name only. Raises ValueError for
        missing members, duplicate names or entries that are not regular
        files.
        """
        resolved = {}
        if self.archive_format == "zip":
            infos = archive.infolist()
            for member in manifest:
                matches = [info for info in infos if info.filename == member]
                if not matches:
                    raise ValueError(
                        f"Verified member '{member}' is not present in archive "
                        f"'{archive.filename if hasattr(archive, 'filename') else ''}'."
                    )
                if len(matches) > 1:
                    raise ValueError(
                        f"Member '{member}' appears {len(matches)} times in the "
                        "archive; verified_members requires unique member names."
                    )
                info = matches[0]
                if not self._is_regular_zip_member(info):
                    raise ValueError(
                        f"Verified member '{member}' in the archive is not a "
                        "regular file."
                    )
                resolved[member] = info
        else:
            infos = archive.getmembers()
            for member in manifest:
                matches = [info for info in infos if info.name == member]
                if not matches:
                    raise ValueError(
                        f"Verified member '{member}' is not present in the archive."
                    )
                if len(matches) > 1:
                    raise ValueError(
                        f"Member '{member}' appears {len(matches)} times in the "
                        "archive; verified_members requires unique member names."
                    )
                info = matches[0]
                if not info.isfile():
                    raise ValueError(
                        f"Verified member '{member}' in the archive is not a "
                        "regular file (directories, links and special files are "
                        "not allowed)."
                    )
                resolved[member] = info
        return resolved

    @staticmethod
    def _is_regular_zip_member(info):
        """
        Return True if a ZipInfo entry is a regular file.

        Directory entries (name ending in ``"/"``) are rejected. When Unix
        mode bits are stored in the external attributes, non-regular file
        types (symlinks, devices, ...) are rejected as well.
        """
        if info.is_dir():
            return False
        unix_mode = info.external_attr >> 16
        if unix_mode:
            import stat  # pylint: disable=import-outside-toplevel

            file_type = stat.S_IFMT(unix_mode)
            if file_type != 0 and not stat.S_ISREG(unix_mode):
                return False
        return True

    def _extract_verified_set(self, archive_fname, stage_dir, manifest):
        """
        Extract exactly the manifest members into *stage_dir* and verify each
        extracted file's SHA-256 digest against the manifest.

        Everything is written to the staging directory first; the caller is
        responsible for publishing or discarding it.
        """
        try:
            if self.archive_format == "zip":
                archive = ZipFile(archive_fname, "r")
            else:
                archive = TarFile.open(archive_fname, "r")
        except Exception as exc:
            raise ValueError(
                f"Could not open archive '{archive_fname}': {exc}"
            ) from exc

        with archive:
            resolved = self._resolve_verified_members(archive, manifest)
            for member, expected_digest in manifest.items():
                info = resolved[member]
                destination = os.path.join(stage_dir, *member.split("/"))
                parent = os.path.dirname(destination)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                if self.archive_format == "zip":
                    source = archive.open(info)
                else:
                    source = archive.extractfile(info)
                    if source is None:  # pragma: no cover - guarded by isfile check
                        raise ValueError(
                            f"Verified member '{member}' could not be read from the archive."
                        )
                hasher = hashlib.sha256()
                try:
                    with open(destination, "wb") as output:
                        while True:
                            chunk = source.read(65536)
                            if not chunk:
                                break
                            hasher.update(chunk)
                            output.write(chunk)
                finally:
                    source.close()
                actual_digest = hasher.hexdigest()
                if actual_digest != expected_digest:
                    raise ValueError(
                        f"SHA-256 digest mismatch for verified member '{member}': "
                        f"expected {expected_digest} but the archive member has "
                        f"{actual_digest}."
                    )

    def _build_delivery(self, archive_fname, delivery_dir, manifest):
        """
        Build a complete verified set at *delivery_dir*.

        Members are extracted and verified inside a unique staging directory
        on the same filesystem and then published atomically. If anything
        fails, the staging directory is removed and an existing delivery
        directory is left untouched.
        """
        delivery_dir = os.path.abspath(delivery_dir)
        parent = os.path.dirname(delivery_dir)
        os.makedirs(parent, exist_ok=True)
        stage_dir = tempfile.mkdtemp(prefix=".stage-verified-", dir=parent)
        try:
            self._extract_verified_set(archive_fname, stage_dir, manifest)
            if os.path.exists(delivery_dir):
                # Publish via a directory swap so that a complete new set is
                # only visible once every member has been verified. The old
                # set is moved aside first and removed after the swap.
                backup_dir = os.path.join(
                    parent, f".old-verified-{os.getpid()}-{uuid.uuid4().hex}"
                )
                os.rename(delivery_dir, backup_dir)
                try:
                    os.rename(stage_dir, delivery_dir)
                except OSError:
                    # Roll back so the previously delivered paths stay usable.
                    os.rename(backup_dir, delivery_dir)
                    raise
                shutil.rmtree(backup_dir, ignore_errors=True)
            else:
                os.rename(stage_dir, delivery_dir)
        except BaseException:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise

    def fetch_verified(self, pooch, fname, downloader=None, progressbar=False):
        """
        Fetch *fname* with a verified member manifest.

        This is the entry point used by :meth:`pooch.Pooch.fetch` when the
        processor was constructed with ``verified_members``. It implements
        the full reuse/rebuild state machine:

        * Configuration and manifest are validated on every call.
        * If a complete set for the current (file name, format, archive
          digest, manifest) identity exists on disk and every member digest
          checks out, its stable absolute paths are returned without touching
          the archive or the downloader.
        * If the archive is missing but a complete set for the same file
          name/format/manifest exists, that set is reused as well.
        * Otherwise the archive is obtained and verified with the standard
          Pooch rules and the whole member set is extracted and verified
          before the paths are delivered.

        A cross-process lock and deterministic identity directories make
        concurrent fetches from multiple processes return the same paths.
        """
        self._check_verified_config()
        known_hash = pooch.registry[fname]
        _validate_registry_sha256(known_hash)

        full_path = pooch.abspath / fname
        full_path_str = str(full_path)
        root = self._verified_root(full_path_str)
        manifest_id = _manifest_identity(self.verified_members)

        # Digest of the archive as it exists at the start of this call.
        archive_digest_start = (
            file_hash(full_path_str) if os.path.isfile(full_path_str) else None
        )

        # Fast path: exact identity match and all delivered members verify.
        if archive_digest_start is not None:
            delivery = self._delivery_dir(root, archive_digest_start, manifest_id)
            if self._set_is_complete(delivery, self.verified_members):
                get_logger().debug(
                    "Reusing verified member set for '%s' (archive %s).",
                    fname,
                    archive_digest_start[:12],
                )
                return self._delivery_paths(delivery, self.verified_members)
        else:
            # The original archive may have been removed after a previous
            # delivery; reuse a complete set without invoking the downloader.
            delivery = self._find_complete_delivery(
                root, manifest_id, self.verified_members, preferred_digest=None
            )
            if delivery is not None:
                return self._delivery_paths(delivery, self.verified_members)

        lock_path = os.path.join(root, ".locks", f"{manifest_id}.lock")
        with _cross_process_lock(lock_path):
            # Another process/thread may have built the set while we waited.
            if archive_digest_start is not None:
                delivery = self._delivery_dir(root, archive_digest_start, manifest_id)
                if self._set_is_complete(delivery, self.verified_members):
                    return self._delivery_paths(delivery, self.verified_members)
            else:
                delivery = self._find_complete_delivery(
                    root, manifest_id, self.verified_members, preferred_digest=None
                )
                if delivery is not None:
                    return self._delivery_paths(delivery, self.verified_members)

            # No complete usable set: obtain and verify the archive the usual
            # way, then rebuild the complete verified set.
            self._ensure_archive(
                pooch,
                fname,
                full_path,
                known_hash,
                downloader=downloader,
                progressbar=progressbar,
            )

            archive_digest = file_hash(full_path_str)
            delivery = self._delivery_dir(root, archive_digest, manifest_id)
            if not self._set_is_complete(delivery, self.verified_members):
                get_logger().info(
                    "Building verified member set for '%s' from archive '%s'.",
                    fname,
                    full_path_str,
                )
                self._build_delivery(full_path_str, delivery, self.verified_members)
            return self._delivery_paths(delivery, self.verified_members)

    def _call_verified(self, fname, pooch):
        """
        Handle a direct processor call (or :func:`pooch.retrieve`) in verified
        members mode.

        When called with a :class:`~pooch.Pooch` instance and an archive path
        inside its storage, delegate to :meth:`fetch_verified` using the
        corresponding registry file name. Otherwise run a self-contained
        verified extraction next to the archive.
        """
        if pooch is not None and hasattr(pooch, "abspath") and hasattr(
            pooch, "registry"
        ):
            try:
                key = os.path.relpath(
                    os.path.abspath(str(fname)), os.path.abspath(str(pooch.abspath))
                )
            except ValueError:
                key = None
            if key is not None:
                key = key.replace(os.sep, "/")
                if key in pooch.registry:
                    return self.fetch_verified(pooch, key)
        return self._fetch_verified_standalone(fname)

    def _fetch_verified_standalone(self, fname):
        """Verified extraction for direct calls without a Pooch registry."""
        self._check_verified_config()
        manifest = self.verified_members
        archive_full = os.path.abspath(str(fname))
        root = self._verified_root(archive_full)
        manifest_id = _manifest_identity(manifest)

        archive_digest = (
            file_hash(archive_full) if os.path.isfile(archive_full) else None
        )
        if archive_digest is not None:
            delivery = self._delivery_dir(root, archive_digest, manifest_id)
            if self._set_is_complete(delivery, manifest):
                return self._delivery_paths(delivery, manifest)
        else:
            delivery = self._find_complete_delivery(
                root, manifest_id, manifest, preferred_digest=None
            )
            if delivery is not None:
                return self._delivery_paths(delivery, manifest)

        lock_path = os.path.join(root, ".locks", f"{manifest_id}.lock")
        with _cross_process_lock(lock_path):
            if archive_digest is not None:
                delivery = self._delivery_dir(root, archive_digest, manifest_id)
                if self._set_is_complete(delivery, manifest):
                    return self._delivery_paths(delivery, manifest)
            else:
                delivery = self._find_complete_delivery(
                    root, manifest_id, manifest, preferred_digest=None
                )
                if delivery is not None:
                    return self._delivery_paths(delivery, manifest)

            if archive_digest is None:
                raise FileNotFoundError(
                    f"Cannot build verified members: archive '{archive_full}' "
                    "does not exist and no complete verified set is cached."
                )
            delivery = self._delivery_dir(root, archive_digest, manifest_id)
            if not self._set_is_complete(delivery, manifest):
                self._build_delivery(archive_full, delivery, manifest)
            return self._delivery_paths(delivery, manifest)


class Unzip(ExtractorProcessor):  # pylint: disable=too-few-public-methods
    """
    Processor that unpacks a zip archive and returns a list of all files.

    Use with :meth:`pooch.Pooch.fetch` or :func:`pooch.retrieve` to unzip a
    downloaded data file into a folder in the local data store. The
    method/function will return a list with the names of the unzipped files
    instead of the zip archive.

    The output folder is ``{fname}.unzip``.

    Parameters
    ----------
    members : list or None
        If None, will unpack all files in the zip archive. Otherwise, *members*
        must be a list of file names to unpack from the archive. Only these
        files will be unpacked.
    extract_dir : str or None
        If None, files will be unpacked to the default location (a folder in
        the same location as the downloaded zip file, with the suffix
        ``.unzip`` added). Otherwise, files will be unpacked to
        ``extract_dir``, which is interpreted as a *relative path* (relative to
        the cache location provided by :func:`pooch.retrieve` or
        :meth:`pooch.Pooch.fetch`).
    verified_members : dict or None
        If not None, enable verified extraction. The dictionary maps exact
        member paths inside the zip archive (using ``"/"`` separators; no
        empty, ``"."`` or ``".."`` segments and no backslashes) to the
        expected 64 character lowercase hexadecimal SHA-256 digest of each
        member. When enabled, *members* and *extract_dir* must both be None
        and the registry hash of the zip file must be SHA-256 (a bare digest
        or a ``sha256:`` prefixed one). The processor verifies every delivered
        member on each fetch and only re-extracts when a member is missing or
        has changed, returning the absolute paths sorted by member name. The
        verified set is cached under ``{fname}.verified/zip/`` keyed by the
        zip digest and the manifest, so the same set of paths is reused for
        the same file name, archive format, archive digest and manifest even
        after the original zip is deleted. See :ref:`unpacking` for examples.

    """

    #: Format identifier used in the verified-set cache key.
    archive_format = "zip"

    @property
    def suffix(self):
        """
        String appended to unpacked archive folder name.
        Only used if extract_dir is None.
        """
        return ".unzip"

    def _all_members(self, fname):
        """Return all members from a given archive."""
        with ZipFile(fname, "r") as zip_file:
            return zip_file.namelist()

    def _extract_file(self, fname, extract_dir):
        """
        This method receives an argument for the archive to extract and the
        destination path.
        """
        with ZipFile(fname, "r") as zip_file:
            if self.members is None:
                get_logger().info(
                    "Unzipping contents of '%s' to '%s'", fname, extract_dir
                )
                # Unpack all files from the archive into our new folder
                zip_file.extractall(path=extract_dir)
            else:
                for member in self.members:
                    get_logger().info(
                        "Extracting '%s' from '%s' to '%s'", member, fname, extract_dir
                    )
                    # If the member is a dir, we need to get the names of the
                    # elements it contains for extraction (ZipFile does not
                    # support dirs on .extract). If it's not a dir, this will
                    # only include the member itself.
                    # Based on:
                    # https://stackoverflow.com/questions/8008829/extract-only-a-single-directory-from-tar
                    subdir_members = [
                        name
                        for name in zip_file.namelist()
                        if os.path.normpath(name).startswith(os.path.normpath(member))
                    ]
                    # Extract the data file from within the archive
                    zip_file.extractall(members=subdir_members, path=extract_dir)


class Untar(ExtractorProcessor):  # pylint: disable=too-few-public-methods
    """
    Processor that unpacks a tar archive and returns a list of all files.

    Use with :meth:`pooch.Pooch.fetch` or :func:`pooch.retrieve` to untar a
    downloaded data file into a folder in the local data store. The
    method/function will return a list with the names of the extracted files
    instead of the archive.

    The output folder is ``{fname}.untar``.


    Parameters
    ----------
    members : list or None
        If None, will unpack all files in the archive. Otherwise, *members*
        must be a list of file names to unpack from the archive. Only these
        files will be unpacked.
    extract_dir : str or None
        If None, files will be unpacked to the default location (a folder in
        the same location as the downloaded tar file, with the suffix
        ``.untar`` added). Otherwise, files will be unpacked to
        ``extract_dir``, which is interpreted as a *relative path* (relative to
        the cache location  provided by :func:`pooch.retrieve` or
        :meth:`pooch.Pooch.fetch`).
    verified_members : dict or None
        If not None, enable verified extraction. The dictionary maps exact
        member paths inside the tar archive (using ``"/"`` separators; no
        empty, ``"."`` or ``".."`` segments and no backslashes) to the
        expected 64 character lowercase hexadecimal SHA-256 digest of each
        member. When enabled, *members* and *extract_dir* must both be None
        and the registry hash of the tar archive must be SHA-256 (a bare
        digest or a ``sha256:`` prefixed one). The processor verifies every
        delivered member on each fetch and only re-extracts when a member is
        missing or has changed, returning the absolute paths sorted by member
        name. The verified set is cached under ``{fname}.verified/tar/`` keyed
        by the archive digest and the manifest, so the same set of paths is
        reused for the same file name, archive format, archive digest and
        manifest even after the original tar is deleted. See :ref:`unpacking`
        for examples.
    """

    #: Format identifier used in the verified-set cache key.
    archive_format = "tar"

    @property
    def suffix(self):
        """
        String appended to unpacked archive folder name.
        Only used if extract_dir is None.
        """
        return ".untar"

    def _all_members(self, fname):
        """Return all members from a given archive."""
        with TarFile.open(fname, "r") as tar_file:
            return [info.name for info in tar_file.getmembers()]

    def _extract_file(self, fname, extract_dir):
        """
        This method receives an argument for the archive to extract and the
        destination path.
        """
        with TarFile.open(fname, "r") as tar_file:
            if self.members is None:
                get_logger().info(
                    "Untarring contents of '%s' to '%s'", fname, extract_dir
                )
                # Unpack all files from the archive into our new folder
                tar_file.extractall(path=extract_dir)
            else:
                for member in self.members:
                    get_logger().info(
                        "Extracting '%s' from '%s' to '%s'", member, fname, extract_dir
                    )
                    # If the member is a dir, we need to get the names of the
                    # elements it contains for extraction (TarFile does not
                    # support dirs on .extract). If it's not a dir, this will
                    # only include the member itself.
                    # Based on:
                    # https://stackoverflow.com/questions/8008829/extract-only-a-single-directory-from-tar
                    # Can't use .getnames because extractall expects TarInfo
                    # objects.
                    subdir_members = [
                        info
                        for info in tar_file.getmembers()
                        if os.path.normpath(info.name).startswith(
                            os.path.normpath(member)
                        )
                    ]
                    # Extract the data file from within the archive
                    tar_file.extractall(members=subdir_members, path=extract_dir)


class Decompress:  # pylint: disable=too-few-public-methods
    """
    Processor that decompress a file and returns the decompressed version.

    Use with :meth:`pooch.Pooch.fetch` or :func:`pooch.retrieve` to decompress
    a downloaded data file so that it can be easily opened. Useful for data
    files that take a long time to decompress (exchanging disk space for
    speed).

    Supported decompression methods are LZMA (``.xz``), bzip2 (``.bz2``), and
    gzip (``.gz``).

    File names with the standard extensions (see above) can use
    ``method="auto"`` to automatically determine the compression method. This
    can be overwritten by setting the *method* argument.

    .. note::

        To unpack zip and tar archives with one or more files, use
        :class:`pooch.Unzip` and :class:`pooch.Untar` instead.

    The output file is ``{fname}.decomp`` by default but it can be changed by
    setting the ``name`` parameter.

    .. warning::

        Passing in ``name`` can cause existing data to be lost! For example, if
        a file already exists with the specified name it will be overwritten
        with the new decompressed file content. **Use this option with
        caution.**

    Parameters
    ----------
    method : str
        Name of the compression method. Can be "auto", "lzma", "xz", "bzip2",
        or "gzip".
    name : None or str
        Defines the decompressed file name. The file name will be
        ``{fname}.decomp`` if ``None`` (default) or the given name otherwise.
        Note that the name should **not** include the full (or relative) path,
        it should be just the file name itself.

    """

    modules = {"auto": None, "lzma": lzma, "xz": lzma, "gzip": gzip, "bzip2": bz2}
    extensions = {".xz": "lzma", ".gz": "gzip", ".bz2": "bzip2"}

    def __init__(self, method="auto", name=None):
        self.method = method
        self.name = name

    def __call__(self, fname, action, pooch):
        """
        Decompress the given file.

        The output file will be either ``{fname}.decomp`` or the given *name*
        class attribute.

        Parameters
        ----------
        fname : str
            Full path of the compressed file in local storage.
        action : str
            Indicates what action was taken by :meth:`pooch.Pooch.fetch` or
            :func:`pooch.retrieve`:

            - ``"download"``: File didn't exist locally and was downloaded
            - ``"update"``: Local file was outdated and was re-download
            - ``"fetch"``: File exists and is updated so it wasn't downloaded

        pooch : :class:`pooch.Pooch`
            The instance of :class:`pooch.Pooch` that is calling this.

        Returns
        -------
        fname : str
            The full path to the decompressed file.
        """
        if self.name is None:
            decompressed = fname + ".decomp"
        else:
            decompressed = os.path.join(os.path.dirname(fname), self.name)
        if action in ("update", "download") or not os.path.exists(decompressed):
            get_logger().info(
                "Decompressing '%s' to '%s' using method '%s'.",
                fname,
                decompressed,
                self.method,
            )
            module = self._compression_module(fname)
            with open(decompressed, "w+b") as output:
                with module.open(fname) as compressed:
                    shutil.copyfileobj(compressed, output)
        return decompressed

    def _compression_module(self, fname):
        """
        Get the Python module compatible with fname and the chosen method.

        If the *method* attribute is "auto", will select a method based on the
        extension. If no recognized extension is in the file name, will raise a
        ValueError.
        """
        error_archives = "To unpack zip/tar archives, use pooch.Unzip/Untar instead."
        if self.method not in self.modules:
            message = (
                f"Invalid compression method '{self.method}'. "
                f"Must be one of '{list(self.modules.keys())}'."
            )
            if self.method in {"zip", "tar"}:
                message = " ".join([message, error_archives])
            raise ValueError(message)
        if self.method == "auto":
            ext = os.path.splitext(fname)[-1]
            if ext not in self.extensions:
                message = (
                    f"Unrecognized file extension '{ext}'. "
                    f"Must be one of '{list(self.extensions.keys())}'."
                )
                if ext in {".zip", ".tar"}:
                    message = " ".join([message, error_archives])
                raise ValueError(message)
            return self.modules[self.extensions[ext]]
        return self.modules[self.method]
