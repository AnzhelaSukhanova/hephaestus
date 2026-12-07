"""Read-only access to the results server: HTTP GET only, cached and logged.

The server and the continuous run behind it are never written to. Every
request is a plain GET (a ``Range`` header resumes a cut-off download), and
every response is logged with its size, sha256 and ``Last-Modified``, so a
baseline names exactly the bytes it was computed from.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import http.client
from html.parser import HTMLParser
import json
from pathlib import Path
import threading
import time
from typing import Any, Protocol
import urllib.error
import urllib.parse
import urllib.request


CHUNK = 1 << 20
SIDECAR = '.fetch.json'
PART = '.part'
# Pickles are opaque here: never downloaded, never deserialised.
FORBIDDEN_SUFFIXES = ('.bin',)
TRANSIENT = (OSError, urllib.error.URLError, http.client.HTTPException)


class Response(Protocol):
    status: int
    headers: Mapping[str, str]

    def read(self, amount: int = -1) -> bytes: ...


Opener = Callable[[str, Mapping[str, str], float], AbstractContextManager[Response]]


class FetchError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as source:
        for block in iter(lambda: source.read(CHUNK), b''):
            digest.update(block)
    return digest.hexdigest()


def open_get(url: str, headers: Mapping[str, str], timeout: float):
    request = urllib.request.Request(url, headers=dict(headers), method='GET')
    return urllib.request.urlopen(request, timeout=timeout)


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == 'a':
            href = dict(attrs).get('href')
            if href:
                self.links.append(href)


def parse_listing(html: str) -> list[str]:
    """Relative entries of a directory index page; folders keep their ``/``."""
    parser = _Links()
    parser.feed(html)
    entries: list[str] = []
    for href in parser.links:
        name = urllib.parse.unquote(href)
        if name.startswith(('/', '?', '#', '../')) or '://' in name or name in ('./', '.'):
            continue
        if name not in entries:
            entries.append(name)
    return entries


@dataclass(frozen=True)
class Fetched:
    """A cached response body and what the server said about it."""
    path: Path
    url: str
    size: int
    sha256: str
    last_modified: str | None
    fetched_at: str
    from_cache: bool

    def record(self) -> dict[str, Any]:
        return {'url': self.url, 'size': self.size, 'sha256': self.sha256,
                'last_modified': self.last_modified, 'fetched_at': self.fetched_at}


class ReadOnlyFetcher:
    """GETs files under ``base_url`` into ``cache``, mirroring the URL path."""

    def __init__(self, base_url: str | None, cache: Path, log: Path | None = None, *,
                 opener: Opener = open_get, timeout: float = 60.0, attempts: int = 6,
                 retry_delay: float = 2.0, offline: bool = False) -> None:
        if not base_url and not offline:
            raise FetchError('no results URL: only the cache can be read (offline)')
        self.base_url = (base_url or '').rstrip('/') + '/'
        # Offline: no request is ever sent; only complete cached downloads are served.
        self.offline = offline
        self.cache = cache
        self.log = log
        self.opener = opener
        self.timeout = timeout
        self.attempts = attempts
        self.retry_delay = retry_delay
        self._lock = threading.Lock()

    def url(self, relative: str) -> str:
        return self.base_url + urllib.parse.quote(relative.lstrip('/'))

    def _log(self, event: Mapping[str, Any]) -> None:
        if self.log is None:
            return
        with self._lock:
            self.log.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log, 'a') as sink:
                sink.write(json.dumps(event, sort_keys=True) + '\n')

    def listing(self, relative: str) -> list[str]:
        """Entries of a directory index. Listings are never cached."""
        relative = relative.rstrip('/') + '/' if relative.strip('/') else ''
        if self.offline:
            raise FetchError(f'offline: the listing of {relative or "/"} was not requested')
        url = self.url(relative)
        started = time.monotonic()
        last_error = ''
        for attempt in range(self.attempts):
            try:
                with self.opener(url, {}, self.timeout) as response:
                    body = response.read()
                    status = response.status
                self._log({'method': 'GET', 'url': url, 'status': status, 'bytes': len(body),
                           'kind': 'listing', 'at': utc_now(),
                           'seconds': round(time.monotonic() - started, 3)})
                return parse_listing(body.decode('utf-8', 'replace'))
            except urllib.error.HTTPError as exc:
                self._log({'method': 'GET', 'url': url, 'status': exc.code, 'kind': 'listing',
                           'at': utc_now()})
                raise FetchError(f'GET {url}: HTTP {exc.code}') from exc
            except TRANSIENT as exc:
                last_error = str(exc) or type(exc).__name__
                if attempt + 1 < self.attempts:
                    time.sleep(self.retry_delay)
        raise FetchError(f'GET {url}: {last_error}')

    def cached(self, relative: str) -> Fetched | None:
        """The earlier complete download of ``relative``, if its bytes are still there."""
        target = self.cache / relative.lstrip('/')
        sidecar = target.with_name(target.name + SIDECAR)
        try:
            meta = json.loads(sidecar.read_text())
            size = target.stat().st_size
        except (OSError, ValueError):
            return None
        if not isinstance(meta, dict) or meta.get('size') != size:
            return None
        return Fetched(target, meta['url'], size, meta['sha256'], meta.get('last_modified'),
                       meta['fetched_at'], True)

    def fetch(self, relative: str, refresh: bool = False) -> Fetched:
        """Download ``relative`` (resuming a partial file) and return its cached copy."""
        if relative.endswith(FORBIDDEN_SUFFIXES):
            raise FetchError(f'{relative}: pickles are opaque and are not downloaded')
        if not refresh or self.offline:
            done = self.cached(relative)
            if done is not None:
                return done
        if self.offline:
            raise FetchError(f'offline: {relative} is not in the cache and was not requested')
        url = self.url(relative)
        target = self.cache / relative.lstrip('/')
        part = target.with_name(target.name + PART)
        target.parent.mkdir(parents=True, exist_ok=True)
        if refresh:
            part.unlink(missing_ok=True)
        started = time.monotonic()
        last_error = ''
        last_modified: str | None = None
        for attempt in range(self.attempts):
            offset = part.stat().st_size if part.exists() else 0
            headers = {'Range': f'bytes={offset}-'} if offset else {}
            try:
                with self.opener(url, headers, self.timeout) as response:
                    status = response.status
                    resumed = status == 206 and offset > 0
                    if status not in (200, 206):
                        raise FetchError(f'GET {url}: HTTP {status}')
                    validator = response.headers.get('Last-Modified')
                    if resumed and last_modified not in (None, validator):
                        # The file changed between attempts: start over.
                        part.unlink(missing_ok=True)
                        last_modified = None
                        continue
                    last_modified = validator
                    with open(part, 'ab' if resumed else 'wb') as sink:
                        for block in _blocks(response):
                            sink.write(block)
                    expected = _expected_size(response.headers, offset if resumed else 0)
                size = part.stat().st_size
                if expected is not None and size != expected:
                    last_error = f'{size} of {expected} bytes'
                    continue
                digest = sha256_file(part)
                fetched_at = utc_now()
                part.replace(target)
                meta = {'url': url, 'size': size, 'sha256': digest,
                        'last_modified': last_modified, 'fetched_at': fetched_at}
                target.with_name(target.name + SIDECAR).write_text(
                    json.dumps(meta, indent=2, sort_keys=True) + '\n')
                self._log({'method': 'GET', 'status': status, 'bytes': size, 'kind': 'file',
                           'at': fetched_at, 'attempts': attempt + 1,
                           'seconds': round(time.monotonic() - started, 3), **meta})
                return Fetched(target, url, size, digest, last_modified, fetched_at, False)
            except urllib.error.HTTPError as exc:
                if exc.code == 416 and offset:
                    part.unlink(missing_ok=True)
                    last_error = 'HTTP 416'
                    continue
                self._log({'method': 'GET', 'url': url, 'status': exc.code, 'kind': 'file',
                           'at': utc_now()})
                raise FetchError(f'GET {url}: HTTP {exc.code}') from exc
            except TRANSIENT as exc:
                last_error = str(exc) or type(exc).__name__
                if attempt + 1 < self.attempts:
                    time.sleep(self.retry_delay)
        self._log({'method': 'GET', 'url': url, 'status': None, 'kind': 'file', 'at': utc_now(),
                   'error': last_error})
        raise FetchError(f'GET {url}: {last_error}')


def _blocks(response: Response) -> Iterator[bytes]:
    while True:
        block = response.read(CHUNK)
        if not block:
            return
        yield block


def _expected_size(headers: Mapping[str, str], offset: int) -> int | None:
    content_range = headers.get('Content-Range')
    if content_range and '/' in content_range:
        total = content_range.rsplit('/', 1)[1]
        if total.isdigit():
            return int(total)
    length = headers.get('Content-Length')
    if length and length.isdigit():
        return offset + int(length)
    return None
