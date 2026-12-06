.. _allowed-origins:

Allowed HTTPS origins
=====================

When your data is served by several mirrors (or behind redirects), you can pin
a :class:`~pooch.Pooch` instance to an explicit list of allowed HTTPS origins.
Every request made by :meth:`pooch.Pooch.fetch` (a GET) and
:meth:`pooch.Pooch.is_available` (a HEAD) is then checked against that list,
hop by hop across redirects.

Enabling the policy
-------------------

Pass ``allowed_origins`` to :func:`pooch.create` (or directly to
:class:`~pooch.Pooch`). The argument is a list (possibly empty) of origin
strings of the form ``https://host[:port]``:

.. code:: python

    import pooch

    GOODBOY = pooch.create(
        path=pooch.os_cache("myproject"),
        base_url="https://data.example.com/myproject/{version}/",
        version="v1.0",
        registry={
            "data.txt": "9081wo2eb2gc0u...",
            "subdir/other.csv": "1234abcd...",
        },
        allowed_origins=[
            "https://data.example.com",
            "https://mirror-a.example.org",
            "https://mirror-b.example.org:8443",
        ],
    )

The rules for each list entry are strict:

* the scheme must be ``https``;
* the host is an ASCII DNS name and is matched case-insensitively
  (``https://Mirror-A.Example.org`` and ``https://mirror-a.example.org`` are
  the same origin);
* the port is optional and defaults to ``443``; an explicit port must be an
  integer from ``1`` to ``65535``;
* the entry must not contain a path, credentials (``user:pass@``), a query
  string or a fragment.

Any invalid entry raises :class:`ValueError` when the :class:`~pooch.Pooch` is
created. An empty list (``allowed_origins=[]``) is valid and enables the policy
with no origin allowed, so every fetch and availability check fails with
:class:`ValueError` until you replace the list.

If ``allowed_origins`` is omitted or ``None`` (the default), the Pooch keeps
the original unrestricted behavior. Such an instance can never be switched to
the policy later: calling :meth:`~pooch.Pooch.set_allowed_origins` on it
raises :class:`ValueError`.

Replacing the list
------------------

Use :meth:`pooch.Pooch.set_allowed_origins` to replace the **entire** list at
any time. This is useful when a mirror is retired or its address changes:

.. code:: python

    # Mirror A has been withdrawn; keep only the other origins.
    GOODBOY.set_allowed_origins(
        [
            "https://data.example.com",
            "https://mirror-b.example.org:8443",
        ]
    )

The new list is validated before the old one is touched, so an invalid
replacement raises :class:`ValueError` and leaves the previous list in force.
The replacement takes effect immediately -- you do not need to wait for a
network response, and requests already in flight re-check the complete chain
they produced against the list current when they finish.

Request chains and redirects
----------------------------

Requests always start from :meth:`pooch.Pooch.get_url` for the file. Pooch
issues the request itself with redirect following disabled and walks the chain
manually:

* before every hop, the URL's origin must be an HTTPS origin on the list that
  is currently in effect;
* a relative ``Location`` header is resolved against the previous hop URL
  with standard URL resolution;
* at most five redirects are followed;
* an origin mismatch, a non-HTTPS hop, or exceeding the redirect limit raises
  :class:`ValueError`. These failures are not retried.

:meth:`~pooch.Pooch.is_available` uses HEAD and never reads the response body;
it returns ``True`` only when the final status is ``200`` (after the same
chain checks and the final list re-check).

Cache reuse and mirror withdrawal
---------------------------------

A cached file is reused without any network request only when **all** of the
following hold:

1. the file passes the original registry digest verification;
2. the originally requested URL is exactly the current
   :meth:`~pooch.Pooch.get_url` for the file;
3. every origin the download chain actually traversed is still on the current
   list.

To make this possible, Pooch stores a small provenance record (the requested
URL and the ordered list of traversed origins) in a metadata file inside the
cache directory. A cache that has no provenance record -- for example a file
downloaded by an older Pooch or by an instance without the policy -- is
treated as a miss and re-downloaded and digest-verified with the original
rules.

This gives the intended mirror-rotation behavior. Suppose ``f.txt`` was
downloaded through ``data.example.com`` redirecting to ``mirror-a.example.org``
while ``g.txt`` went to ``mirror-b.example.org`` directly:

.. code:: python

    GOODBOY.set_allowed_origins(["https://data.example.com",
                                 "https://mirror-b.example.org:8443"])

    GOODBOY.fetch("g.txt")  # recorded chain only uses allowed origins -> cache hit
    GOODBOY.fetch("f.txt")  # chain recorded mirror-a -> cache miss, re-download

When a list change removes an origin that a completed request chain used, the
result is not delivered: ``fetch`` raises :class:`ValueError`, the file is not
moved into the cache (an existing cached copy is left untouched), and
``is_available`` raises instead of returning a result.

Reopening the same cache directory with a new :class:`~pooch.Pooch` instance
judges the stored provenance against that instance's own
``allowed_origins`` list, so different programs or configurations sharing a
cache directory can have different policies.

Restrictions while the policy is enabled
----------------------------------------

Because the origin policy owns the whole request chain, a Pooch created with
``allowed_origins`` rejects custom components that would bypass the checks:

* ``p.fetch(fname, downloader=...)`` with a non-``None`` downloader raises
  :class:`ValueError`;
* ``p.fetch(fname, processor=...)`` with a non-``None`` processor raises
  :class:`ValueError`;
* ``p.is_available(fname, downloader=...)`` with a non-``None`` downloader
  raises :class:`ValueError`.

Instances created without ``allowed_origins`` keep supporting custom
downloaders and processors exactly as before.

.. note::

    The policy constrains the origins Pooch talks to; it does not disable
    TLS certificate verification. Use the normal trust configuration
    (for example the ``REQUESTS_CA_BUNDLE`` environment variable) when talking
    to servers with certificates signed by a private CA.
