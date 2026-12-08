"""Fetch the pinned PEP 517 wheel artifacts without resolving an index."""

from __future__ import annotations

import hashlib
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import IO, cast
from urllib.parse import urlsplit

MAX_WHEEL_BYTES = 32 * 1024 * 1024
ATTEMPTS = 3
SOCKET_TIMEOUT = 8


class RejectRedirects(urllib.request.HTTPRedirectHandler):
    """Pinned artifact URLs must not redirect to another origin or scheme."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


def open_url(url: str) -> IO[bytes]:
    return cast(IO[bytes], urllib.request.build_opener(RejectRedirects()).open(url, timeout=SOCKET_TIMEOUT))


def fetch(url: str, expected: str) -> bytes:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "files.pythonhosted.org"
        or not re.fullmatch(r"[a-f0-9]{64}", expected)
        or not re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", Path(parsed.path).name)
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("invalid pinned wheel entry")
    # Python's socket.create_connection tries the resolved addresses in turn,
    # with a timeout per address. Do not pin a CDN address or relax TLS.
    for attempt in range(ATTEMPTS):
        try:
            with open_url(url) as response:
                data = response.read(MAX_WHEEL_BYTES + 1)
        except OSError:
            if attempt + 1 == ATTEMPTS:
                raise
            time.sleep(attempt + 1)
            continue
        if len(data) > MAX_WHEEL_BYTES or hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("wheel size or SHA-256 verification failed")
        return data
    raise AssertionError("unreachable wheel fetch state")


def install(manifest: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for line in manifest.read_text(encoding="utf-8").splitlines():
        expected, url = line.split()
        name = Path(urlsplit(url).path).name
        data = fetch(url, expected)
        target = destination / name
        target.write_bytes(data)
        print(f"{name}: verified SHA-256", flush=True)


if __name__ == "__main__":
    install(Path(sys.argv[1]), Path(sys.argv[2]))
