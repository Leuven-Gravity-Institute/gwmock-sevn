"""The table manifest and the digest-checked fetch, without the network."""

from __future__ import annotations

import errno
import gzip
import hashlib
import http.client
import http.server
import io
import ssl
import tarfile
import threading
import urllib.error
from email.message import Message
from pathlib import Path

import pytest

from gwmock_sevn import tables

pytestmark = pytest.mark.unit


def _archive(files: dict[str, bytes], table_set: str) -> bytes:
    """A GitLab-style archive: everything under ``<prefix>/tables/<set>/``."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path, content in files.items():
            info = tarfile.TarInfo(f"sevn-abc-abc-tables-{table_set}/tables/{table_set}/{path}")
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


@pytest.fixture
def fake_manifest(monkeypatch, tmp_path):
    """A one-set manifest with two files, and a cache in tmp_path."""
    files = {"0001/mass.dat": b"1 2 3\n", "0001/time.dat": b"4 5 6\n"}
    recorded = {
        path: {"size": len(content), "sha256": hashlib.sha256(content).hexdigest()} for path, content in files.items()
    }
    manifest = {"repository": "x", "commit": "abc", "sets": {"tracks": recorded}}
    monkeypatch.setattr(tables, "manifest", lambda commit=tables.SEVN_COMMIT: manifest)
    monkeypatch.setenv("GWMOCK_SEVN_CACHE", str(tmp_path / "cache"))
    return files


def _serve(monkeypatch, payloads: list[bytes | urllib.error.HTTPError]) -> list[str]:
    """Answer successive downloads with *payloads*; return the URLs requested."""
    requested: list[str] = []

    class _Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def _urlopen(url, timeout):
        requested.append(url)
        payload = payloads.pop(0)
        if isinstance(payload, Exception):
            raise payload
        return _Response(payload)

    monkeypatch.setattr(tables.urllib.request, "urlopen", _urlopen)
    monkeypatch.setattr(tables.time, "sleep", lambda seconds: None)
    return requested


def test_the_bundled_manifest_names_the_vendored_commit():
    """The executable's SEVN commit has a manifest, and it lists the default track sets."""
    sets = tables.table_sets()
    assert "SEVNtracks_parsec_ov05_AGB" in sets
    assert "SEVNtracks_parsec_pureHe36" in sets
    recorded = tables.manifest()["sets"]["SEVNtracks_parsec_ov05_AGB"]
    assert all(len(entry["sha256"]) == 64 and entry["size"] > 0 for entry in recorded.values())


def test_the_installed_sevn_and_the_manifest_name_the_same_commit():
    """The tables default to the commit the installed executable was built from."""
    from importlib.resources import files

    vendored = (files("gwmock_sevn") / "data" / "VENDORED").read_text()
    assert f"commit = {tables.SEVN_COMMIT}" in vendored
    assert tables.manifest()["commit"] == tables.SEVN_COMMIT


def test_tables_are_kept_in_the_user_cache_unless_told_otherwise(monkeypatch, tmp_path):
    """``GWMOCK_SEVN_CACHE`` comes first, then ``XDG_CACHE_HOME``, then ``~/.cache``."""
    monkeypatch.setattr(tables.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("GWMOCK_SEVN_CACHE", str(tmp_path / "explicit"))
    assert tables.cache_root() == tmp_path / "explicit"

    monkeypatch.delenv("GWMOCK_SEVN_CACHE")
    assert tables.cache_root() == tmp_path / "xdg" / "gwmock-sevn"

    monkeypatch.delenv("XDG_CACHE_HOME")
    assert tables.cache_root() == tmp_path / "home" / ".cache" / "gwmock-sevn"


def test_an_unknown_set_is_refused(fake_manifest):
    """An unknown set is refused."""
    with pytest.raises(ValueError, match="No table set 'other'"):
        tables.fetch("other")


def test_an_unknown_commit_is_refused():
    """An unknown commit is refused."""
    with pytest.raises(ValueError, match="No table manifest for SEVN commit"):
        tables.manifest("0" * 40)


def test_a_set_is_downloaded_once_and_verified(monkeypatch, fake_manifest):
    """A set is downloaded once and verified."""
    requested = _serve(monkeypatch, [_archive(fake_manifest, "tracks")])

    directory = tables.fetch("tracks")
    again = tables.fetch("tracks")

    assert directory == again
    assert len(requested) == 1
    assert f"sha={tables.SEVN_COMMIT}" in requested[0]
    assert requested[0].endswith("path=tables/tracks")
    assert (directory / "0001" / "mass.dat").read_bytes() == b"1 2 3\n"


def test_the_folders_of_the_archive_are_passed_over(monkeypatch, fake_manifest):
    """GitLab's archives also list the folders that hold the files."""
    buffer = io.BytesIO(_archive(fake_manifest, "tracks"))
    with tarfile.open(fileobj=buffer) as tar:
        files = [(member, tar.extractfile(member).read()) for member in tar.getmembers()]
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        folder = tarfile.TarInfo("sevn-abc-abc-tables-tracks/tables/tracks/0001")
        folder.type = tarfile.DIRTYPE
        tar.addfile(folder)
        for member, content in files:
            tar.addfile(member, io.BytesIO(content))
    _serve(monkeypatch, [buffer.getvalue()])

    directory = tables.fetch("tracks")

    assert {path: (directory / path).read_bytes() for path in fake_manifest} == fake_manifest


def test_a_cached_set_that_was_altered_is_downloaded_again(monkeypatch, fake_manifest):
    """A cached file that no longer has its digest is never used."""
    archive = _archive(fake_manifest, "tracks")
    requested = _serve(monkeypatch, [archive, archive])
    altered = tables.fetch("tracks") / "0001" / "mass.dat"
    altered.write_bytes(b"9 9 9\n")

    directory = tables.fetch("tracks")

    assert len(requested) == 2
    assert (directory / "0001" / "mass.dat").read_bytes() == b"1 2 3\n"


def test_a_file_that_does_not_match_its_digest_is_refused(monkeypatch, fake_manifest, tmp_path):
    """A file that does not match its digest is refused."""
    tampered = dict(fake_manifest, **{"0001/mass.dat": b"9 9 9\n"})
    _serve(monkeypatch, [_archive(tampered, "tracks")])

    with pytest.raises(OSError, match="differ from their recorded SHA-256"):
        tables.fetch("tracks")
    # Nothing is left where a later run would take it for the verified set.
    assert not list((tmp_path / "cache").rglob("mass.dat"))


def test_a_missing_file_is_refused(monkeypatch, fake_manifest):
    """A missing file is refused."""
    _serve(monkeypatch, [_archive({"0001/mass.dat": fake_manifest["0001/mass.dat"]}, "tracks")])

    with pytest.raises(OSError, match="missing or differ"):
        tables.fetch("tracks")


def test_a_rate_limited_request_is_retried(monkeypatch, fake_manifest):
    """A rate limited request is retried."""
    limited = urllib.error.HTTPError("u", 429, "Too Many Requests", Message(), None)
    requested = _serve(monkeypatch, [limited, _archive(fake_manifest, "tracks")])

    tables.fetch("tracks")

    assert len(requested) == 2


def test_a_request_refused_for_another_reason_is_not_retried(monkeypatch, fake_manifest):
    """Only a rate limit passes with waiting."""
    missing = urllib.error.HTTPError("u", 404, "Not Found", Message(), None)
    requested = _serve(monkeypatch, [missing, _archive(fake_manifest, "tracks")])

    with pytest.raises(urllib.error.HTTPError, match="404"):
        tables.fetch("tracks")

    assert len(requested) == 1


def _refused(status: int, **headers: str) -> urllib.error.HTTPError:
    """The error of a request answered with *status*."""
    message = Message()
    for name, value in headers.items():
        message[name.replace("_", "-")] = value
    return urllib.error.HTTPError("u", status, "refused", message, None)


PASSING = {
    "request timeout": _refused(408),
    "rate limit": _refused(429),
    "server error": _refused(500),
    "bad gateway": _refused(502),
    "unavailable": _refused(503),
    "gateway timeout": _refused(504),
    "no connection": urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")),
    "connection reset": ConnectionResetError(104, "Connection reset by peer"),
    "closed without an answer": http.client.RemoteDisconnected("Remote end closed connection without response"),
    "timeout": TimeoutError("The read operation timed out"),
    "broken encryption": ssl.SSLEOFError(8, "EOF occurred in violation of protocol"),
    "network down": OSError(errno.ENETDOWN, "Network is down"),
}


@pytest.mark.parametrize("failure", PASSING.values(), ids=PASSING.keys())
def test_a_failure_that_can_pass_is_retried(monkeypatch, fake_manifest, failure):
    """The second attempt succeeds, and its files are the ones kept."""
    requested = _serve(monkeypatch, [failure, _archive(fake_manifest, "tracks")])

    directory = tables.fetch("tracks")

    assert len(requested) == 2
    assert {path: (directory / path).read_bytes() for path in fake_manifest} == fake_manifest


@pytest.mark.parametrize(
    "answer", ["cut off", "empty", "a web page", "altered", "a compressed web page", "cut off before it was compressed"]
)
def test_an_answer_that_is_not_a_whole_archive_is_retried(monkeypatch, fake_manifest, answer):
    """The connection reports no error for any of these."""
    archive = _archive(fake_manifest, "tracks")
    middle = len(archive) // 2
    bad = {
        "cut off": archive[:middle],
        "empty": b"",
        "a web page": b"<html>Please log in</html>",
        "altered": archive[:middle] + bytes([archive[middle] ^ 1]) + archive[middle + 1 :],
        "a compressed web page": gzip.compress(b"<html>Please log in</html>"),
        "cut off before it was compressed": gzip.compress(gzip.decompress(archive)[:600]),
    }
    requested = _serve(monkeypatch, [bad[answer], archive])

    directory = tables.fetch("tracks")

    assert len(requested) == 2
    assert {path: (directory / path).read_bytes() for path in fake_manifest} == fake_manifest


@pytest.mark.parametrize("framing", ["length", "chunks", "until closed"])
def test_an_answer_that_is_cut_off_is_retried(monkeypatch, tmp_path, framing):
    """A real server closes the connection after half of the body, then sends all of it."""
    body = _archive({"a.dat": bytes(range(256)) * 20000}, "tracks")
    sent: list[int] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            part = body if sent else body[: len(body) // 2]
            sent.append(len(part))
            self.close_connection = True
            self.send_response(200)
            if framing == "length":
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(part)
            elif framing == "until closed":
                self.end_headers()
                self.wfile.write(part)
            else:
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"%x\r\n" % len(body) + part + (b"\r\n0\r\n\r\n" if part == body else b""))

        def log_message(self, *args):
            pass

    monkeypatch.setattr(tables.time, "sleep", lambda seconds: None)
    target = tmp_path / "archive"
    with http.server.HTTPServer(("127.0.0.1", 0), _Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            tables._download(f"http://127.0.0.1:{server.server_port}/", target)
        finally:
            server.shutdown()

    assert sent == [len(body) // 2, len(body)]
    assert target.read_bytes() == body


@pytest.mark.parametrize(
    "failure",
    [http.client.IncompleteRead(b""), TimeoutError(), OSError(errno.EHOSTUNREACH, "No route to host")],
    ids=["cut off", "timeout", "no route"],
)
def test_a_download_that_breaks_off_starts_again(monkeypatch, fake_manifest, failure):
    """A failure while the body is read is retried like one of the request."""
    archive = _archive(fake_manifest, "tracks")

    class _BreaksOff(io.BytesIO):
        def read(self, size=-1):
            raise failure

    answers = [_BreaksOff(), io.BytesIO(archive)]
    monkeypatch.setattr(tables.urllib.request, "urlopen", lambda url, timeout: answers.pop(0))
    monkeypatch.setattr(tables.time, "sleep", lambda seconds: None)
    target = tables.cache_root().parent / "archive"

    tables._download("u", target)

    assert answers == []
    assert target.read_bytes() == archive


@pytest.mark.parametrize("failure", [PASSING["unavailable"], PASSING["no connection"]], ids=["answer", "connection"])
def test_a_failure_that_lasts_is_reported(monkeypatch, fake_manifest, tmp_path, failure):
    """After the last attempt the error says what was tried and what went wrong."""
    requested = _serve(monkeypatch, [failure] * 10)

    with pytest.raises(
        OSError, match=r"path=tables/tracks: 6 attempts failed, the last with \w+Error: .*refused"
    ) as raised:
        tables.fetch("tracks")

    assert raised.value.__cause__ is failure
    assert len(requested) == 6
    assert not list((tmp_path / "cache").rglob("mass.dat"))


@pytest.mark.parametrize("status", [400, 401, 403, 404, 410, 501])
def test_an_answer_that_waiting_cannot_change_is_not_retried(monkeypatch, fake_manifest, status):
    """The server's own error is raised at once."""
    requested = _serve(monkeypatch, [_refused(status), _archive(fake_manifest, "tracks")])

    with pytest.raises(urllib.error.HTTPError, match=str(status)):
        tables.fetch("tracks")

    assert len(requested) == 1


@pytest.mark.parametrize("step", ["open", "write"])
@pytest.mark.parametrize(
    "failure",
    [
        OSError(errno.ENOSPC, "No space left on device"),
        TimeoutError(errno.ETIMEDOUT, "A network file system timed out"),
    ],
    ids=["full disk", "timeout"],
)
def test_a_failure_of_the_local_disk_is_not_retried(monkeypatch, failure, step):
    """Only failures of the download are, even where the disk raises an error of the same class."""

    class _Broken(io.BytesIO):
        def write(self, block):
            raise failure

    class _Target:
        def open(self, mode):
            if step == "open":
                raise failure
            return _Broken()

    requested = _serve(monkeypatch, [_archive({"a.dat": b"the table"}, "tracks")] * 2)

    with pytest.raises(type(failure)) as raised:
        tables._download("u", _Target())

    assert raised.value is failure
    assert len(requested) == (step == "write")


@pytest.mark.parametrize(
    ("failure", "pauses"),
    [
        pytest.param(_refused(429), [15, 30, 60, 120, 240], id="rate limit"),
        pytest.param(_refused(503), [1, 2, 4, 8, 16], id="server in trouble"),
        pytest.param(ConnectionResetError(), [1, 2, 4, 8, 16], id="connection"),
        pytest.param(_refused(429, Retry_After="7"), [7] * 5, id="the server says how long"),
        pytest.param(_refused(503, Retry_After="0"), [0] * 5, id="the server says now"),
        pytest.param(_refused(429, Retry_After="86400"), [300] * 5, id="the server says too long"),
        pytest.param(
            _refused(503, Retry_After="Wed, 21 Oct 2026 07:28:00 GMT"), [1, 2, 4, 8, 16], id="the server gives a date"
        ),
    ],
)
def test_the_pauses_between_attempts(monkeypatch, fake_manifest, failure, pauses):
    """They double, unless the server says how long to wait; and they are bounded."""
    _serve(monkeypatch, [failure] * 10)
    slept: list[float] = []
    monkeypatch.setattr(tables.time, "sleep", slept.append)

    with pytest.raises(OSError, match="6 attempts failed"):
        tables.fetch("tracks")

    assert slept == pauses


def test_an_archive_entry_cannot_escape_the_cache(monkeypatch, fake_manifest, tmp_path):
    """Only manifest paths are extracted, so ``../`` entries are never written."""
    hostile = dict(fake_manifest, **{"../../escape.dat": b"x"})
    _serve(monkeypatch, [_archive(hostile, "tracks")])

    tables.fetch("tracks")

    assert not list(tmp_path.rglob("escape.dat"))


def test_concurrent_fetches_download_once_and_never_replace_a_verified_set(monkeypatch, fake_manifest):
    """A second fetcher waits for the first, then finds the set verified and leaves it alone."""
    import threading

    started = threading.Event()
    release = threading.Event()
    requested: list[str] = []
    archive = _archive(fake_manifest, "tracks")

    def _slow_download(url, target):
        requested.append(url)
        started.set()
        release.wait(5)
        target.write_bytes(archive)

    monkeypatch.setattr(tables, "_download", _slow_download)
    results: list[Path] = []
    first = threading.Thread(target=lambda: results.append(tables.fetch("tracks")))
    first.start()
    started.wait(5)
    second = threading.Thread(target=lambda: results.append(tables.fetch("tracks")))
    second.start()
    release.set()
    first.join(10)
    second.join(10)

    assert len(requested) == 1
    assert len(results) == 2
    assert results[0] == results[1]
    assert (results[0] / "0001" / "mass.dat").read_bytes() == b"1 2 3\n"
