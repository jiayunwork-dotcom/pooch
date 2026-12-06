.. _unpacking:

Unpacking archives
==================

Let's say our data file is actually a zip (or tar) archive with a collection of
files.
We may want to store an unpacked version of the archive or extract just a
single file from it.
We can do both operations with the :class:`pooch.Unzip` and
:class:`pooch.Untar` processors.

For example, to extract a single file from a zip archive:

.. code:: python

    from pooch import Unzip


    def fetch_zipped_file():
        """
        Load a large zipped sample data as a pandas.DataFrame.
        """
        # Extract the file "actual-data-file.txt" from the archive
        unpack = Unzip(members=["actual-data-file.txt"])
        # Pass in the processor to unzip the data file
        fnames = GOODBOY.fetch("zipped-data-file.zip", processor=unpack)
        # Returns the paths of all extract members (in our case, only one)
        fname = fnames[0]
        # fname is now the path of the unzipped file ("actual-data-file.txt")
        # which can be loaded by pandas directly
        data = pandas.read_csv(fname)
        return data

By default, the :class:`~pooch.Unzip` processor (and similarly the
:class:`~pooch.Untar` processor) will create a new folder in the same location
as the downloaded archive file, and give it the same name as the archive file
with the suffix ``.unzip`` (or ``.untar``) appended.

If you want to change the location of the unpacked files, you can provide a
parameter ``extract_dir`` to the processor to tell it where you want to unpack
the files:

.. code:: python

    from pooch import Untar


    def fetch_and_unpack_tar_file():
        """
        Unpack a file from a tar archive to a custom subdirectory in the cache.
        """
        # Extract a single file from the archive, to a specific location
        unpack_to_custom_dir = Untar(members=["actual-data-file.txt"],
                                     extract_dir="custom_folder")
        # Pass in the processor to untar the data file
        fnames = GOODBOY.fetch("tarred-data-file.tar.gz", processor=unpack)
        # Returns the paths of all extract members (in our case, only one)
        fname = fnames[0]
        return fname


To extract all files into a folder and return the path to each file, omit the
``members`` parameter:

.. code:: python

    def fetch_zipped_archive():
        """
        Load all files from a zipped archive.
        """
        fnames = GOODBOY.fetch("zipped-archive.zip", processor=Unzip())
        return fnames

Use :class:`pooch.Untar` to do the exact same for tar archives (with optional
compression).


.. _verified-members:

Verifying the extracted members
--------------------------------

The archive itself is checksummed against the registry every time Pooch fetches
it, but the *unpacked* files live on disk afterwards and can be modified or
deleted by something else between calls. The :class:`~pooch.Unzip` and
:class:`~pooch.Untar` processors can therefore take a ``verified_members``
manifest: a dictionary mapping the exact paths of the members you want to use to
their expected SHA-256 digests. Every fetch then re-checks the digest of each
delivered file on disk and only returns the paths when the complete set is
correct, re-extracting (and, if needed, re-downloading the archive) otherwise.

The manifest rules are strict and violations raise ``ValueError``:

* It must be a non-empty dictionary.
* Keys are archive-internal paths split by ``"/"``. Each segment must be
  non-empty and must not be ``"."`` or ``".."``; backslashes are not allowed.
* Values must be 64 character **lowercase** hexadecimal SHA-256 digests.
* Matching is by the complete member name only (no prefix or ``"./"``
  normalization).
* When ``verified_members`` is set, ``members`` and ``extract_dir`` must both be
  ``None`` and the registry entry of the archive must be a SHA-256 hash (a bare
  64 character digest or one with a ``sha256:`` prefix).
* A specified member that is missing, appears more than once, is not a regular
  file (a directory, symlink, ...), or whose digest does not match raises
  ``ValueError``.

The return value is a list of **absolute paths sorted by member name**.

The repository ships two small fixtures for this workflow:
``pooch/tests/data/store.zip`` and ``pooch/tests/data/store.tar.gz``. Both
contain the same two regular files (their SHA-256 digest is
``baee0894dba14b12085eacb204284b97e362f4f3e5a5807693cc90ef415c1b2d``):

.. code:: text

    store/tiny-data.txt
    store/subdir/tiny-data.txt

A manifest for either archive is therefore:

.. code:: python

    verified_manifest = {
        "store/tiny-data.txt": (
            "baee0894dba14b12085eacb204284b97e362f4f3e5a5807693cc90ef415c1b2d"
        ),
        "store/subdir/tiny-data.txt": (
            "baee0894dba14b12085eacb204284b97e362f4f3e5a5807693cc90ef415c1b2d"
        ),
    }

Use it with :class:`~pooch.Unzip` for the ``store.zip`` fixture (the registry
hash of the archive is
``0498d2a001e71051bbd2acd2346f38da7cbd345a633cb7bf0f8a20938714b51a``):

.. code:: python

    import pooch

    # A Pooch that knows the store.zip fixture (here served from the Pooch
    # repository on GitHub; point base_url at your own data source instead).
    goodboy = pooch.create(
        path="./pooch-cache",
        base_url="https://github.com/fatiando/pooch/raw/v1.8.2/pooch/tests/data/",
        registry={
            "store.zip": "0498d2a001e71051bbd2acd2346f38da7cbd345a633cb7bf0f8a20938714b51a",
        },
    )

    fnames = goodboy.fetch(
        "store.zip",
        processor=pooch.Unzip(verified_members=verified_manifest),
    )
    # fnames is the absolute paths of the two verified members, sorted by
    # member name:
    #   [...]/store.zip.verified/zip/<archive-sha256>/<manifest-sha256>/store/subdir/tiny-data.txt
    #   [...]/store.zip.verified/zip/<archive-sha256>/<manifest-sha256>/store/tiny-data.txt
    for fname in fnames:
        with open(fname) as stream:
            print(stream.read())

For the gzipped tar fixture ``store.tar.gz`` (archive SHA-256
``088c7f4e0f1859b1c769bb6065de24376f366374817ede8691a6ac2e49f29511``), pass
the same manifest to :class:`~pooch.Untar`:

.. code:: python

    goodboy = pooch.create(
        path="./pooch-cache",
        base_url="https://github.com/fatiando/pooch/raw/v1.8.2/pooch/tests/data/",
        registry={
            "store.tar.gz": "sha256:088c7f4e0f1859b1c769bb6065de24376f366374817ede8691a6ac2e49f29511",
        },
    )

    fnames = goodboy.fetch(
        "store.tar.gz",
        processor=pooch.Untar(verified_members=verified_manifest),
    )
    # [...]/store.tar.gz.verified/tar/<archive-sha256>/<manifest-sha256>/store/subdir/tiny-data.txt
    # [...]/store.tar.gz.verified/tar/<archive-sha256>/<manifest-sha256>/store/tiny-data.txt

The verified set is stored next to the archive under
``<archive>.verified/<format>/<archive-sha256>/<manifest-sha256>/``. The
directory is keyed by the four things the delivered set depends on: the file
name, the archive format (``zip`` or ``tar``), the archive digest at the start
of the fetch, and the member manifest. This gives the following guarantees:

* Repeated fetches (even with a freshly created :class:`~pooch.Pooch` instance
  pointing at the same cache) re-check every member digest and return the same
  absolute paths when everything is correct.
* A complete verified set is reused even if the original archive has since been
  deleted; in that case the downloader is **not** called.
* If a member file is corrupted or missing, the whole set is rebuilt into a
  staging directory and published only after every member has been extracted
  and verified. A failed rebuild leaves the previously delivered set untouched.
* A different manifest or a different archive digest gets its own keyed
  directory, so switching manifests or archives never rewrites or deletes paths
  returned by an earlier fetch.
* When several processes share one cache and fetch the same inputs
  concurrently, a cross-process lock plus the deterministic keyed paths make
  all of them return the same complete set of paths.

Passing ``verified_members=None`` (the default) keeps the original
``Unzip``/``Untar`` behaviour with the ``{fname}.unzip`` / ``{fname}.untar``
folders and the ``members``/``extract_dir`` options unchanged.

