"""Read-only, cached access to a results server (``src.tools.p0_qa.fetch``)."""
from collections.abc import Mapping
import hashlib
import json
from pathlib import Path
import urllib.error
import urllib.parse

import pytest

from src.tools.p0_qa.fetch import FetchError, ReadOnlyFetcher, open_get, parse_listing


BASE = 'https://results.invalid'
MODIFIED = 'Mon, 07 Dec 2026 14:39:15 GMT'


class _Response:
    def __init__(self, status: int, body: bytes, headers: Mapping[str, str],
                 cut: int | None = None) -> None:
        self.status = status
        self.headers = dict(headers)
        self._body = body if cut is None else body[:cut]
        self._offset = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, amount: int = -1) -> bytes:
        end = len(self._body) if amount < 0 else self._offset + amount
        block = self._body[self._offset:end]
        self._offset += len(block)
        return block


class FakeServer:
    """Files by path, directory listings derived from them, every request recorded."""

    def __init__(self, files: Mapping[str, bytes]) -> None:
        self.files = dict(files)
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.cut_once: dict[str, int] = {}

    def listing(self, folder: str) -> bytes | None:
        prefix = folder
        names: list[str] = []
        for path in self.files:
            if not path.startswith(prefix):
                continue
            head, separator, _ = path[len(prefix):].partition('/')
            name = head + separator
            if name not in names:
                names.append(name)
        if not names:
            return None
        links = ''.join(f'<a href="{urllib.parse.quote(name)}">{name}</a>' for name in names)
        return f'<html><a href="../">../</a>{links}</html>'.encode()

    def __call__(self, url: str, headers: Mapping[str, str], timeout: float) -> _Response:
        assert url.startswith(BASE + '/')
        self.requests.append((url, dict(headers)))
        path = urllib.parse.unquote(url[len(BASE) + 1:])
        if path == '' or path.endswith('/'):
            body = self.listing(path)
            if body is None:
                raise urllib.error.HTTPError(url, 404, 'Not Found', {}, None)  # type: ignore[arg-type]
            return _Response(200, body, {})
        if path not in self.files:
            raise urllib.error.HTTPError(url, 404, 'Not Found', {}, None)  # type: ignore[arg-type]
        body = self.files[path]
        start = 0
        if 'Range' in headers:
            start = int(headers['Range'].removeprefix('bytes=').rstrip('-'))
        sent = {'Last-Modified': MODIFIED, 'Content-Length': str(len(body) - start)}
        if start:
            sent['Content-Range'] = f'bytes {start}-{len(body) - 1}/{len(body)}'
        cut = self.cut_once.pop(path, None)
        return _Response(206 if start else 200, body[start:], sent, cut)

    def requested(self) -> list[str]:
        return [url[len(BASE) + 1:] for url, _ in self.requests]


def fetcher(server: FakeServer, tmp_path: Path, **options) -> ReadOnlyFetcher:
    return ReadOnlyFetcher(BASE, tmp_path / 'cache', tmp_path / 'log.jsonl', opener=server,
                           retry_delay=0, **options)


def test_listing_keeps_entries_and_drops_navigation() -> None:
    html = ('<a href="../">../</a><a href="?C=N">sort</a><a href="/root">root</a>'
            '<a href="segment-1/">segment-1/</a><a href="a%20b.json">a b.json</a>'
            '<a href="https://elsewhere.invalid/x">x</a><a href="segment-1/">again</a>')
    assert parse_listing(html) == ['segment-1/', 'a b.json']


def test_real_requests_are_get_only() -> None:
    # The only opener of the module builds a GET request; nothing else can be sent.
    import inspect
    source = inspect.getsource(open_get)
    assert "method='GET'" in source
    assert 'data=' not in source


def test_fetch_caches_hashes_and_logs(tmp_path: Path) -> None:
    body = b'{"a": 1}' * 100
    server = FakeServer({'continuous/segment-1/summary.json': body})
    access = fetcher(server, tmp_path)
    first = access.fetch('continuous/segment-1/summary.json')
    assert first.path == tmp_path / 'cache/continuous/segment-1/summary.json'
    assert first.path.read_bytes() == body
    assert (first.size, first.sha256) == (len(body), hashlib.sha256(body).hexdigest())
    assert first.last_modified == MODIFIED and first.from_cache is False
    again = access.fetch('continuous/segment-1/summary.json')
    assert again.from_cache is True and again.sha256 == first.sha256
    assert server.requested() == ['continuous/segment-1/summary.json']
    events = [json.loads(line) for line in (tmp_path / 'log.jsonl').read_text().splitlines()]
    assert [(event['method'], event['status'], event['bytes'], event['sha256'])
            for event in events] == [('GET', 200, len(body), first.sha256)]


def test_cut_off_download_resumes_with_a_range_request(tmp_path: Path) -> None:
    body = bytes(range(256)) * 40
    server = FakeServer({'f.zip': body})
    server.cut_once['f.zip'] = 1000
    fetched = fetcher(server, tmp_path).fetch('f.zip')
    assert fetched.path.read_bytes() == body
    assert [headers.get('Range') for _, headers in server.requests] == [None, 'bytes=1000-']
    assert not list((tmp_path / 'cache').glob('*.part'))


def test_a_changed_cached_size_is_not_served_from_the_cache(tmp_path: Path) -> None:
    server = FakeServer({'f.json': b'12345'})
    access = fetcher(server, tmp_path)
    cached = access.fetch('f.json')
    cached.path.write_bytes(b'12')
    assert access.cached('f.json') is None
    assert access.fetch('f.json').path.read_bytes() == b'12345'


def test_pickles_are_never_requested(tmp_path: Path) -> None:
    server = FakeServer({'bugs/run/3/program.kt.bin': b'pickle'})
    with pytest.raises(FetchError, match='pickles are opaque'):
        fetcher(server, tmp_path).fetch('bugs/run/3/program.kt.bin')
    assert server.requests == []


def test_missing_file_is_an_error_not_an_empty_result(tmp_path: Path) -> None:
    with pytest.raises(FetchError, match='HTTP 404'):
        fetcher(FakeServer({}), tmp_path).fetch('absent.json')
    assert not (tmp_path / 'cache/absent.json').exists()


def test_offline_serves_the_cache_and_sends_nothing(tmp_path: Path) -> None:
    server = FakeServer({'a/f.json': b'{}'})
    fetcher(server, tmp_path).fetch('a/f.json')
    server.requests.clear()
    offline = ReadOnlyFetcher(None, tmp_path / 'cache', opener=server, offline=True)
    assert offline.fetch('a/f.json').path.read_bytes() == b'{}'
    assert offline.fetch('a/f.json', refresh=True).from_cache is True
    with pytest.raises(FetchError, match='offline'):
        offline.fetch('a/other.json')
    with pytest.raises(FetchError, match='offline'):
        offline.listing('a')
    assert server.requests == []


def test_a_server_is_required_unless_offline(tmp_path: Path) -> None:
    for missing in (None, ''):
        with pytest.raises(FetchError, match='no results URL'):
            ReadOnlyFetcher(missing, tmp_path / 'cache')
