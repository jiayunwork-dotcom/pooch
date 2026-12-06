# Copyright (c) 2018 The Pooch Developers.
# Distributed under the terms of the BSD 3-Clause License.
# SPDX-License-Identifier: BSD-3-Clause
#
# This code is part of the Fatiando a Terra project (https://www.fatiando.org)
#
"""
Allowed HTTPS origins for :class:`pooch.Pooch` data mirrors.

When a :class:`~pooch.Pooch` is created with ``allowed_origins`` (a list of
``"https://host[:port]"`` strings), :meth:`pooch.Pooch.fetch` (HTTP GET) and
:meth:`pooch.Pooch.is_available` (HTTP HEAD) are restricted to the origins on
that list. Redirect chains are followed manually (at most five redirects) so
that the origin of every hop can be checked against the list currently in
effect.

The origins actually traversed by a successful download are recorded, together
with the originally requested URL, in a small JSON metadata file inside the
local cache directory. A cached file is reused only when its digest still
matches the registry, the requested URL is unchanged, and every recorded
origin is still on the current list.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .downloaders import DEFAULT_TIMEOUT

#: Maximum number of redirects that a request chain is allowed to follow.
MAX_REDIRECT_FOLLOWS = 5

#: Name of the JSON file storing download provenance in the cache directory.
ORIGINS_METADATA_FILENAME = ".pooch-allowed-origins.json"

#: HTTP status codes that indicate a redirect (with a Location header).
REDIRECT_STATUSES = {301, 302, 303, 307, 308}

#: A single DNS label: 1-63 ASCII letters/digits/hyphens, no leading or
#: trailing hyphen. All-numeric labels (as in IPv4 literals) are accepted.
_DNS_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


class OriginPolicyError(ValueError):
    """
    A request chain violated the allowed-origins policy.

    This is a :class:`ValueError`, as required by the public contract, but it
    is kept as a separate type so that the download retry loop can let policy
    failures propagate immediately instead of retrying them.
    """


def _validate_dns_host(host, raw_origin):
    """
    Validate that *host* is an ASCII DNS name (or an IPv4-like literal).

    Returns the lower-cased host. Raises :class:`ValueError` otherwise.
    """
    if not host:
        raise ValueError(f"Invalid allowed origin '{raw_origin}': missing host name.")
    if any(ord(char) > 127 for char in host):
        raise ValueError(
            f"Invalid allowed origin '{raw_origin}': the host must be an "
            "ASCII DNS name."
        )
    # Tolerate a single trailing root dot (e.g. "example.com.").
    if host.endswith("."):
        host = host[:-1]
        if not host:
            raise ValueError(
                f"Invalid allowed origin '{raw_origin}': missing host name."
            )
    if len(host) > 253 or any(
        not _DNS_LABEL_RE.match(label) for label in host.split(".")
    ):
        raise ValueError(
            f"Invalid allowed origin '{raw_origin}': '{host}' is not a valid "
            "ASCII DNS host name."
        )
    return host.lower()


def parse_origin_key(origin):
    """
    Validate one allowed-origin entry and return its canonical key.

    The entry must have the form ``https://host[:port]`` where *host* is an
    ASCII DNS name (case-insensitive) and *port* is an integer between 1 and
    65535 (omitted means 443). Paths, credentials, queries and fragments are
    not allowed.

    Parameters
    ----------
    origin : str
        The origin string to validate.

    Returns
    -------
    key : tuple
        A ``(scheme, host_lower, port)`` tuple with the default port filled
        in (443 for HTTPS).

    Raises
    ------
    ValueError
        If the entry is not a valid allowed HTTPS origin.
    """
    if not isinstance(origin, str):
        raise ValueError(
            "Allowed origins must be strings of the form "
            f"'https://host[:port]'; got {type(origin).__name__}."
        )
    if not origin:
        raise ValueError("Allowed origin entries must not be empty.")
    # The grammar is the literal "https://" scheme; case-insensitivity is
    # granted for the DNS host only.
    if not origin.startswith("https://"):
        raise ValueError(
            f"Invalid allowed origin '{origin}': it must start with 'https://'."
        )
    authority = origin[len("https://") :]

    if any(
        char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in authority
    ):
        raise ValueError(
            f"Invalid allowed origin '{origin}': it must not contain "
            "whitespace or control characters."
        )

    # The entry is an origin only: no path, query, fragment or userinfo.
    for delimiter, component in (
        ("/", "path"),
        ("?", "query"),
        ("#", "fragment"),
        ("@", "credentials"),
    ):
        if delimiter in authority:
            raise ValueError(
                f"Invalid allowed origin '{origin}': an origin must not include "
                f"a {component} component."
            )

    if ":" in authority:
        host, _, port_text = authority.rpartition(":")
        if not port_text or not port_text.isascii() or not port_text.isdigit():
            raise ValueError(
                f"Invalid allowed origin '{origin}': the port must be an integer "
                "between 1 and 65535 (omit it to use 443)."
            )
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ValueError(
                f"Invalid allowed origin '{origin}': port {port} is outside the "
                "allowed range 1-65535."
            )
    else:
        host = authority
        port = 443

    host = _validate_dns_host(host, origin)
    return ("https", host, port)


def validate_origins(origins):
    """
    Validate and normalize a complete allowed-origins list.

    Parameters
    ----------
    origins : list or tuple of str
        The candidate list. An empty list is valid and enables the policy
        with no allowed origins.

    Returns
    -------
    items : list of str
        A fresh list with the validated entries exactly as supplied.
    keys : tuple of tuple
        The canonical ``(scheme, host, port)`` keys, one per entry.

    Raises
    ------
    ValueError
        If *origins* is not a sequence of valid origin strings. The caller is
        responsible for keeping the previous list untouched on failure.
    """
    if isinstance(origins, (str, bytes)) or not isinstance(origins, Sequence):
        raise ValueError(
            "allowed_origins must be a list of 'https://host[:port]' strings "
            "(the list may be empty)."
        )
    items = list(origins)
    keys = tuple(parse_origin_key(item) for item in items)
    return items, keys


def origin_key_for_url(url):
    """
    Return the canonical ``(scheme, host_lower, port)`` key of a request URL.

    The default port is filled in (443 for HTTPS, 80 for HTTP). Raises
    :class:`OriginPolicyError` (a :class:`ValueError`) if the URL has no host
    or an invalid port.
    """
    if not isinstance(url, str) or not url:
        raise OriginPolicyError(f"Invalid request URL {url!r}.")
    try:
        parsed = urlsplit(url)
    except ValueError as error:  # pragma: no cover - urlsplit is very lenient
        raise OriginPolicyError(f"Invalid request URL '{url}'.") from error
    scheme = (parsed.scheme or "").lower()
    host = parsed.hostname
    if not host:
        raise OriginPolicyError(f"Request URL '{url}' has no host name.")
    try:
        port = parsed.port
    except ValueError as error:
        raise OriginPolicyError(f"Request URL '{url}' has an invalid port.") from error
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, host.lower(), port)


def origin_string(key):
    """
    Render a canonical origin key as ``https://host`` (or ``...:port``).
    """
    scheme, host, port = key
    default_port = 443 if scheme == "https" else 80
    if port == default_port:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def check_hop_origin(url, allowed_keys):
    """
    Check that the origin of the next hop *url* is an HTTPS origin in
    *allowed_keys* (an iterable of canonical keys).

    Returns the canonical key of the hop. Raises :class:`OriginPolicyError`
    if the scheme is not HTTPS or the origin is not on the list.
    """
    key = origin_key_for_url(url)
    if key[0] != "https":
        raise OriginPolicyError(
            f"Refusing to request '{url}': only HTTPS origins are allowed, "
            f"but the URL uses the {key[0]!r} scheme."
        )
    if key not in tuple(allowed_keys):
        raise OriginPolicyError(
            f"Origin '{origin_string(key)}' (from URL '{url}') is not on the "
            "current allowed-origins list."
        )
    return key


def follow_origin_chain(
    method,
    url,
    keys_provider,
    *,
    timeout=DEFAULT_TIMEOUT,
    max_redirects=MAX_REDIRECT_FOLLOWS,
    stream=False,
):
    """
    Perform *method* (``"GET"`` or ``"HEAD"``) from *url*, following the
    redirect chain manually while enforcing the origin policy at every hop.

    Before each request the origin of the current URL is checked against the
    list returned by calling *keys_provider* at that moment, so replacing the
    list while a chain is in flight affects subsequent hops. Relative
    redirect targets are resolved against the previous hop URL with
    :func:`urllib.parse.urljoin`. At most *max_redirects* redirects are
    followed.

    Parameters
    ----------
    method : str
        ``"GET"`` or ``"HEAD"``.
    url : str
        The starting URL (normally ``Pooch.get_url(fname)``).
    keys_provider : callable
        Zero-argument callable returning the current iterable of canonical
        allowed-origin keys.
    timeout : float
        Timeout passed to :mod:`requests`.
    max_redirects : int
        Maximum number of redirects to follow.
    stream : bool
        Whether to stream the final response (used for GET downloads).

    Returns
    -------
    response : requests.Response
        The final (non-redirect) response. The caller is responsible for
        reading/closing it.
    chain : list of tuple
        The canonical origin keys of every request actually made, in order.

    Raises
    ------
    OriginPolicyError
        If a hop uses a non-HTTPS or disallowed origin, or the redirect limit
        is exceeded. This is a :class:`ValueError` and is not retried.
    """
    # Lazy import so that importing pooch.origins does not require requests.
    import requests  # pylint: disable=C0415

    method = method.upper()
    requester = requests.get if method == "GET" else requests.head

    chain = []
    current_url = url
    redirects_followed = 0

    while True:
        # Read the list afresh for every hop: set_allowed_origins replaces the
        # whole list and must take effect without waiting for this response.
        allowed_keys = keys_provider()
        hop_key = check_hop_origin(current_url, allowed_keys)
        chain.append(hop_key)

        response = requester(
            current_url,
            timeout=timeout,
            allow_redirects=False,
            stream=stream,
        )

        location = (
            response.headers.get("location") if hasattr(response, "headers") else None
        )
        if response.status_code in REDIRECT_STATUSES and location:
            if redirects_followed >= max_redirects:
                response.close()
                raise OriginPolicyError(
                    f"Redirect chain starting at '{url}' exceeded the maximum "
                    f"of {max_redirects} followed redirects."
                )
            # Resolve relative Location headers against the previous hop URL.
            current_url = urljoin(current_url, location)
            redirects_followed += 1
            response.close()
            continue

        return response, chain


def origins_metadata_path(cache_dir):
    """Return the path of the provenance metadata file for *cache_dir*."""
    return Path(cache_dir) / ORIGINS_METADATA_FILENAME


def load_origin_records(cache_dir):
    """
    Load the download-provenance records stored in *cache_dir*.

    Returns a mapping ``fname -> {"url": str, "origins": [str, ...]}``.
    A missing, unreadable or corrupt metadata file yields an empty mapping so
    that every file is treated as having no recorded provenance (a cache
    miss).
    """
    path = origins_metadata_path(cache_dir)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    files = data.get("files", data)
    return files if isinstance(files, dict) else {}


def save_origin_records(cache_dir, records):
    """
    Atomically write the provenance *records* mapping to *cache_dir*.
    """
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "files": records}
    fd, tmp_name = tempfile.mkstemp(
        prefix=".pooch-origins-", suffix=".json", dir=str(cache_dir)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, origins_metadata_path(cache_dir))
    except BaseException:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise


def record_is_reusable(record, requested_url, allowed_keys):
    """
    Decide whether a cached file's provenance record permits a cache hit.

    All of the following must hold:

    * the record is well formed and records at least one origin;
    * the originally requested URL is exactly *requested_url* (the current
      ``Pooch.get_url(fname)``);
    * every recorded origin canonicalizes to a key in *allowed_keys*.

    The digest check is performed separately by the caller. A missing record
    or an unknown/removed origin returns ``False`` (a cache miss).
    """
    if not isinstance(record, dict):
        return False
    if record.get("url") != requested_url:
        return False
    recorded_origins = record.get("origins")
    if not isinstance(recorded_origins, list) or not recorded_origins:
        return False
    recorded_keys = []
    for entry in recorded_origins:
        try:
            recorded_keys.append(parse_origin_key(entry))
        except ValueError:
            return False
    current_keys = tuple(allowed_keys)
    return all(key in current_keys for key in recorded_keys)
