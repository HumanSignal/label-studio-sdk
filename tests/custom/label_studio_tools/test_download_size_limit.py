"""Media downloads are written to disk in chunks and stop at a maximum size."""

import base64
import gzip
import json
import threading
import tracemalloc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from label_studio_sdk._extensions.label_studio_tools.core.utils import io as io_utils
from label_studio_sdk._extensions.label_studio_tools.core.utils.io import get_base64_content, get_local_path
from label_studio_sdk.converter import Converter
from label_studio_sdk.converter.utils import download

MiB = 1024 * 1024
CHUNK = b"\0" * (64 * 1024)
REDIRECT_BODY_SIZE = 256 * MiB


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    body_size = 4 * MiB
    # Bytes of the last redirect body that reached the client's socket, set once the server stops writing it
    redirect_body_sent = None
    redirect_body_done = threading.Event()
    # Connections the server accepted
    connections = 0
    lock = threading.Lock()

    def _send_body(self, size):
        sent = 0
        for _ in range(size // len(CHUNK)):
            try:
                self.wfile.write(CHUNK)
            except (BrokenPipeError, ConnectionResetError):
                break
            sent += len(CHUNK)
        return sent

    def do_GET(self):
        size = self.body_size
        if self.path.startswith("/sized/"):
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            self._send_body(size)
        elif self.path.startswith("/unsized/"):
            # No Content-Length: the body ends when the connection closes
            self.protocol_version = "HTTP/1.0"
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.end_headers()
            self._send_body(size)
        elif self.path.startswith("/gzip/"):
            compressed = gzip.compress(b"\0" * size)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(compressed)))
            self.end_headers()
            self.wfile.write(compressed)
        elif self.path.startswith("/redirect/"):
            # A redirect to a small file, with a body far larger than any download limit
            self.send_response(302)
            self.send_header("Location", "/sized/" + self.path[len("/redirect/") :])
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(REDIRECT_BODY_SIZE))
            self.end_headers()
            try:
                _Handler.redirect_body_sent = self._send_body(REDIRECT_BODY_SIZE)
            finally:
                _Handler.redirect_body_done.set()
        elif self.path.startswith("/storage-data/uploaded/"):
            # The storage proxy fails, so the download falls back to the legacy upload path
            self.send_error(400)
        elif self.path.startswith("/data/upload/"):
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            self._send_body(size)
        elif self.path.startswith(("/empty-redirect/", "/short-redirect/", "/gzip-redirect/")):
            # A redirect like the presign endpoint's: an empty or short body on a keep-alive connection
            prefix, name = self.path[1:].split("/", 1)
            body = {
                "empty-redirect": b"",
                "short-redirect": b"<html>See Other</html>",
                "gzip-redirect": gzip.compress(b"\0" * 64 * 1024),
            }[prefix]
            self.send_response(303)
            self.send_header("Location", "/sized/" + name)
            if prefix == "gzip-redirect":
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def handle(self):
        with _Handler.lock:
            _Handler.connections += 1
        try:
            super().handle()
        except ConnectionResetError:
            # The client closed the connection after a redirect without reading its body
            pass

    def log_message(self, *args):
        pass


@pytest.fixture
def media_server():
    _Handler.body_size = 4 * MiB
    _Handler.redirect_body_sent = None
    _Handler.redirect_body_done.clear()
    _Handler.connections = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def _no_label_studio_env(monkeypatch):
    for name in ("LABEL_STUDIO_URL", "LABEL_STUDIO_HOST", "LABEL_STUDIO_API_KEY", "LABEL_STUDIO_ACCESS_TOKEN"):
        monkeypatch.delenv(name, raising=False)


def _download(url, cache_dir):
    return get_local_path(url, cache_dir=str(cache_dir), download_resources=True)


def test_download_is_written_to_disk_without_holding_the_body_in_memory(media_server, tmp_path):
    _Handler.body_size = 32 * MiB

    tracemalloc.start()
    try:
        path = _download(f"{media_server}/sized/big.png", tmp_path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    with open(path, "rb") as f:
        assert len(f.read()) == 32 * MiB
    # Reading the whole body at once would need at least 32 MiB
    assert peak < 8 * MiB


@pytest.mark.parametrize("kind", ["sized", "unsized", "gzip"])
def test_download_over_the_limit_is_rejected(media_server, tmp_path, kind):
    with io_utils.max_download_size(1 * MiB):
        with pytest.raises(io_utils.DownloadTooLargeError):
            _download(f"{media_server}/{kind}/big.png", tmp_path)

    # Nothing is left in the cache, so a later export doesn't reuse a partial file
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("kind", ["sized", "unsized", "gzip"])
def test_download_within_the_limit_is_saved(media_server, tmp_path, kind):
    with io_utils.max_download_size(4 * MiB):
        path = _download(f"{media_server}/{kind}/ok.png", tmp_path)

    with open(path, "rb") as f:
        assert f.read() == b"\0" * (4 * MiB)
    assert [p.name for p in tmp_path.iterdir()] == [path.rsplit("/", 1)[-1]]


def test_limit_comes_from_the_environment_by_default(media_server, tmp_path, monkeypatch):
    monkeypatch.setattr(io_utils, "MAX_DOWNLOAD_SIZE", 1 * MiB)

    with pytest.raises(io_utils.DownloadTooLargeError):
        _download(f"{media_server}/sized/big.png", tmp_path)


def test_zero_disables_the_limit(media_server, tmp_path, monkeypatch):
    monkeypatch.setattr(io_utils, "MAX_DOWNLOAD_SIZE", 1 * MiB)

    with io_utils.max_download_size(0):
        path = _download(f"{media_server}/sized/big.png", tmp_path)

    with open(path, "rb") as f:
        assert len(f.read()) == 4 * MiB


def test_converter_download_helper_is_limited(media_server, tmp_path):
    with io_utils.max_download_size(1 * MiB):
        with pytest.raises(io_utils.DownloadTooLargeError):
            download(f"{media_server}/gzip/big.wav", str(tmp_path))

    assert list(tmp_path.iterdir()) == []


def test_base64_content_is_limited(media_server):
    with io_utils.max_download_size(1 * MiB):
        with pytest.raises(io_utils.DownloadTooLargeError):
            get_base64_content(f"{media_server}/gzip/big.pdf")

    with io_utils.max_download_size(4 * MiB):
        assert base64.b64decode(get_base64_content(f"{media_server}/gzip/ok.pdf")) == b"\0" * (4 * MiB)


@pytest.mark.parametrize("session", [None, "session"])
@pytest.mark.parametrize(
    "fetch",
    [
        lambda url, tmp_path: open(_download(url, tmp_path), "rb").read(),
        lambda url, tmp_path: open(download(url, str(tmp_path)), "rb").read(),
        lambda url, tmp_path: base64.b64decode(get_base64_content(url)),
    ],
    ids=["get_local_path", "converter_download", "base64"],
)
def test_redirect_body_is_not_downloaded(media_server, tmp_path, fetch, session):
    # requests reads a redirect's whole body before following it, which the download limit never sees
    _Handler.body_size = 64 * 1024
    with io_utils.http_session(requests.Session() if session else None), io_utils.max_download_size(1 * MiB):
        body = fetch(f"{media_server}/redirect/small.png", tmp_path)

    # The redirect is still followed
    assert body == b"\0" * (64 * 1024)
    assert _Handler.redirect_body_done.wait(10)
    # Only what the kernel buffered before the client closed the connection, not the 256 MiB body
    assert _Handler.redirect_body_sent < 16 * MiB


@pytest.mark.parametrize("redirect", ["empty-redirect", "short-redirect"])
@pytest.mark.parametrize(
    "fetch",
    [
        lambda url, tmp_path: open(_download(url, tmp_path), "rb").read(),
        lambda url, tmp_path: base64.b64decode(get_base64_content(url)),
    ],
    ids=["get_local_path", "base64"],
)
def test_short_redirects_keep_the_connection_alive(media_server, tmp_path, fetch, redirect):
    # An export follows a presign redirect per task, so closing its connection means a new handshake per task
    _Handler.body_size = 64 * 1024
    with io_utils.http_session(requests.Session()):
        for i in range(5):
            assert fetch(f"{media_server}/{redirect}/{i}.png", tmp_path) == b"\0" * (64 * 1024)

    assert _Handler.connections == 1


def test_compressed_redirect_body_is_not_downloaded(media_server, tmp_path):
    # Short on the wire but not once decoded, so it is closed like a large body
    _Handler.body_size = 64 * 1024
    with io_utils.http_session(requests.Session()):
        for i in range(3):
            path = _download(f"{media_server}/gzip-redirect/{i}.png", tmp_path)
            assert open(path, "rb").read() == b"\0" * (64 * 1024)

    # One per closed redirect, plus the one the last download reused
    assert _Handler.connections == 4


def test_base64_fallback_keeps_the_download_limit(media_server):
    _Handler.body_size = 256 * 1024
    url = f"{media_server}/storage-data/uploaded/?filepath=upload/5/big.pdf"

    with io_utils.max_download_size(64 * 1024):
        with pytest.raises(io_utils.DownloadTooLargeError):
            get_base64_content(url, hostname=media_server, access_token="token")

    with io_utils.max_download_size(1 * MiB):
        assert base64.b64decode(get_base64_content(url, hostname=media_server, access_token="token")) == (
            b"\0" * (256 * 1024)
        )


LABEL_CONFIG = """
<View>
  <Image name="image" value="$image"/>
  <RectangleLabels name="label" toName="image">
    <Label value="cat"/>
  </RectangleLabels>
</View>
"""


def _task(task_id, image_url):
    return {
        "id": task_id,
        "data": {"image": image_url},
        "annotations": [
            {
                "id": task_id,
                "completed_by": 1,
                "result": [
                    {
                        "original_width": 100,
                        "original_height": 100,
                        "image_rotation": 0,
                        "value": {"x": 10, "y": 10, "width": 20, "height": 20, "rotation": 0, "rectanglelabels": ["cat"]},
                        "id": f"r{task_id}",
                        "from_name": "label",
                        "to_name": "image",
                        "type": "rectanglelabels",
                    }
                ],
            }
        ],
    }


@pytest.mark.parametrize("fmt", ["COCO_WITH_IMAGES", "YOLO_WITH_IMAGES"])
def test_export_skips_images_over_the_converter_limit(media_server, tmp_path, fmt):
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps([_task(1, f"{media_server}/gzip/big.png")]))
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    converter = Converter(config=LABEL_CONFIG, project_dir=None, download_resources=True, max_download_size=1 * MiB)

    converter.convert(str(input_path), str(output_dir), fmt, is_dir=False)

    assert list((output_dir / "images").glob("*")) == []
    # The limit only applies inside convert()
    assert io_utils._max_download_size.get() is None
