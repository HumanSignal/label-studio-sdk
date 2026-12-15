from __future__ import annotations

import json
import mimetypes
import os
import re
import secrets
import threading
from collections import deque
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from urllib.parse import quote, unquote, urlencode, urlsplit

import httpx
from .protocol import PROTOCOL_VERSION, PreviewFileUpdate

_ALLOWED_BFF_ROUTES = (
    ("GET", re.compile(r"^/api/workspaces/$")),
    ("POST", re.compile(r"^/api/interfaces/$")),
    ("PATCH", re.compile(r"^/api/interfaces/[0-9]+/$")),
    ("POST", re.compile(r"^/api/interfaces/[0-9]+/append_versions/$")),
)
_PATCH_INTERFACE_RE = re.compile(r"^/api/interfaces/([0-9]+)/$")
_APPEND_VERSIONS_RE = re.compile(r"^/api/interfaces/([0-9]+)/append_versions/$")
_MAX_BFF_BODY_BYTES = 5 * 1024 * 1024
_PERMISSION_DENIED_FALLBACK = "You do not have permission to perform this action in Label Studio."
# Interface Components files the sandbox may fetch on first use (FIT-3237): content-hashed chunks, CSS,
# workers and wasm (`<name>.<hash>.<ext>`, also under assets/) and the Phosphor icon chunks
# (`icons/<Name>.js`). The components manifest is never fetched here; it comes from the verified snapshot.
# `.gz`: DocumentCanvas OCR fetches its gzipped English model as a component asset (FIT-3630).
_COMPONENT_FILE_RE = re.compile(r"(?:assets/)?[\w.-]+\.[A-Za-z0-9_-]{8}\.(?:js|css|wasm|gz)|icons/[A-Z][A-Za-z0-9]*\.js")
_MAX_COMPONENT_FILE_BYTES = 64 * 1024 * 1024
# Public sample media Custom Interfaces may load (the create-interface skill's defaults). The playground's fetch
# bridge requests them on the host origin, as the labeling sandbox does in Label Studio, so the host proxies them.
_STATIC_MEDIA_PREFIXES = ("/static/interface-agent-assets/", "/static/samples/")
_MAX_STATIC_MEDIA_BYTES = 64 * 1024 * 1024

# Root-relative media paths Label Studio serves. The sandbox resolves task values such as
# `/static/samples/clip.mp4` against the page that embeds it, which is the Label Studio app in Label Studio
# and this loopback server in the preview, so these are redirected to the Label Studio instance.
_LABEL_STUDIO_MEDIA_PREFIXES = ("/static/", "/data/", "/storage-data/")


# Fixed types for the files the preview serves: `mimetypes` reads the Windows registry, which can lack
# font types or map `.js` to text/plain, and these responses are sent with `X-Content-Type-Options: nosniff`.
_WEB_CONTENT_TYPES = {
    ".css": "text/css",
    ".html": "text/html",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".wasm": "application/wasm",
    # Served as bytes (no Content-Encoding): the OCR engine un-gzips the model itself.
    ".gz": "application/gzip",
    ".otf": "font/otf",
    ".ttf": "font/ttf",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}


def _guess_content_type(name: str) -> str:
    suffix = PurePosixPath(name).suffix.lower()
    return _WEB_CONTENT_TYPES.get(suffix) or mimetypes.guess_type(name)[0] or "application/octet-stream"


class AuthHeaderProvider(Protocol):
    """Upstream auth headers for the next request; ``refresh=True`` renews them after an upstream 401."""

    def __call__(self, *, refresh: bool = False) -> dict[str, str]: ...


class _AuthUnavailable(Exception):
    """The auth header provider failed (for example the PAT was revoked or has expired)."""


def _is_safe_asset_relative(value: str) -> bool:
    if not value or "\\" in value or "\x00" in value:
        return False
    path = PurePosixPath(value)
    return not path.is_absolute() and ".." not in path.parts and path != PurePosixPath(".")


def _label_studio_media_path(raw_path: str) -> str | None:
    """Path and query to request from Label Studio for a root-relative media URL, or None for any other path."""
    path, _, query = raw_path.partition("#")[0].partition("?")
    if not path.startswith(_LABEL_STUDIO_MEDIA_PREFIXES):
        return None
    decoded = path
    while (next_decoded := unquote(decoded)) != decoded:
        decoded = next_decoded
    if "\\" in decoded or "\x00" in decoded or ".." in PurePosixPath(decoded).parts:
        return None
    return f"{path}?{query}" if query else path


def _send_label_studio_media_redirect(handler: BaseHTTPRequestHandler, upstream_origin: str) -> bool:
    """Redirect a root-relative Label Studio media request to the instance; False when the path is not one."""
    media_path = _label_studio_media_path(handler.path)
    if media_path is None:
        return False
    handler.send_response(HTTPStatus.TEMPORARY_REDIRECT)
    handler.send_header("Location", f"{upstream_origin}{media_path}")
    handler.send_header("Content-Length", "0")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    return True


def _coerce_interface_id(value: int | None) -> int | None:
    if value is None:
        return None
    # bool is a subclass of int (`True == 1`); reject it explicitly.
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"interface_id must be an int or None, got {type(value).__name__}")
    return value


class _LoopbackHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class LocalPreviewServer:
    """Two-listener loopback server for static assets and the privileged bridge."""

    def __init__(
        self,
        *,
        asset_root: Path,
        upstream_origin: str,
        auth_header_provider: AuthHeaderProvider | None = None,
        upstream_client: httpx.Client | None = None,
        capability: str | None = None,
        host_capability: str | None = None,
        sandbox_capability: str | None = None,
        bound_interface_id: int | None = None,
        on_interface_bound: Callable[[dict[str, Any]], None] | None = None,
        fetch_components: bool = False,
    ) -> None:
        self.asset_root = Path(asset_root).resolve()
        self.upstream_origin = upstream_origin.rstrip("/")
        # Called for every upstream request, so a long-running preview never sends an expired access token
        # (FIT-3310). The CLI backs it with the SDK client's token handling (`LabelStudio.get_auth_headers`).
        self._auth_header_provider = auth_header_provider
        # Host and sandbox use distinct capability tokens so a leaked sandbox URL
        # cannot authorize host SSE / Save BFF (ticket: per-origin capability).
        self.host_capability = host_capability or capability or secrets.token_urlsafe(32)
        self.sandbox_capability = sandbox_capability or secrets.token_urlsafe(32)
        if self.host_capability == self.sandbox_capability:
            self.sandbox_capability = secrets.token_urlsafe(32)
        # Download Interface Components files into the active snapshot on first use. Off for --offline,
        # where only files a previous run fetched are served.
        self.fetch_components = fetch_components
        self._bound_interface_id = _coerce_interface_id(bound_interface_id)
        self._on_interface_bound = on_interface_bound
        self._upstream_client = upstream_client
        self._owns_upstream_client = upstream_client is None
        self._events: deque[tuple[int, PreviewFileUpdate]] = deque(maxlen=100)
        self._next_event_id = 1
        self._condition = threading.Condition()
        self._stopping = False
        self._create_in_flight = False
        self._host_server: _LoopbackHTTPServer | None = None
        self._sandbox_server: _LoopbackHTTPServer | None = None
        self._threads: list[threading.Thread] = []

    @property
    def capability(self) -> str:
        """Host capability token (kept for callers/tests that still use `.capability`)."""
        return self.host_capability

    @property
    def host_address(self) -> tuple[str, int]:
        if self._host_server is None:
            raise RuntimeError("preview server has not started")
        host, port = self._host_server.server_address[:2]
        return str(host), int(port)

    @property
    def sandbox_address(self) -> tuple[str, int]:
        if self._sandbox_server is None:
            raise RuntimeError("preview server has not started")
        host, port = self._sandbox_server.server_address[:2]
        return str(host), int(port)

    @property
    def host_origin(self) -> str:
        host, port = self.host_address
        return f"http://{host}:{port}"

    @property
    def sandbox_origin(self) -> str:
        host, port = self.sandbox_address
        return f"http://{host}:{port}"

    @property
    def sandbox_shell_url(self) -> str:
        return f"{self.sandbox_origin}/{self.sandbox_capability}/interface-shell.html"

    @property
    def save_enabled(self) -> bool:
        return self._auth_header_provider is not None

    @property
    def url(self) -> str:
        prefix = f"/{self.host_capability}"
        query = urlencode(
            {
                "eventsPath": f"{prefix}/events",
                "bffBasePath": f"{prefix}/bff",
                "sandboxShellUrl": self.sandbox_shell_url,
                "protocolVersion": PROTOCOL_VERSION,
                "saveEnabled": "1" if self.save_enabled else "0",
            }
        )
        return f"{self.host_origin}{prefix}/?{query}"

    def start(self) -> LocalPreviewServer:
        if self._host_server is not None:
            return self
        if not self.asset_root.is_dir():
            raise FileNotFoundError(f"preview asset root does not exist: {self.asset_root}")
        self._upstream_client = self._upstream_client or httpx.Client(timeout=30.0, follow_redirects=False)
        self._host_server = _LoopbackHTTPServer(("127.0.0.1", 0), self._host_handler())
        self._sandbox_server = _LoopbackHTTPServer(("127.0.0.1", 0), self._sandbox_handler())
        for name, server in (("host", self._host_server), ("sandbox", self._sandbox_server)):
            thread = threading.Thread(target=server.serve_forever, name=f"interface-preview-{name}", daemon=True)
            thread.start()
            self._threads.append(thread)
        return self

    def stop(self) -> None:
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
        for server in (self._host_server, self._sandbox_server):
            if server is not None:
                server.shutdown()
                server.server_close()
        for thread in self._threads:
            thread.join(timeout=2)
        if self._owns_upstream_client and self._upstream_client is not None:
            self._upstream_client.close()
        self._host_server = None
        self._sandbox_server = None
        self._threads.clear()

    def __enter__(self) -> LocalPreviewServer:
        return self.start()

    def __exit__(self, *_args: Any) -> None:
        self.stop()

    def publish_file_update(
        self,
        *,
        code: str,
        task: dict[str, Any] | None,
        interface_id: int | None,
        lse_url: str,
        workspace: int | None = None,
    ) -> int:
        coerced_id = _coerce_interface_id(interface_id)
        coerced_workspace = _coerce_interface_id(workspace)
        with self._condition:
            # Never clear a create/SSE bind on null publishes (live reload without sidecar).
            if coerced_id is not None:
                self._bound_interface_id = coerced_id
            # Outbound stream always carries the authoritative bind so the FE stays a dumb consumer.
            payload: PreviewFileUpdate = {
                "code": code,
                "task": task,
                "interfaceId": self._bound_interface_id,
                "lseUrl": lse_url,
                "workspace": coerced_workspace,
            }
            event_id = self._next_event_id
            self._next_event_id += 1
            self._events.append((event_id, payload))
            self._condition.notify_all()
            return event_id

    def _bind_interface_id_from_create_response(self, content: bytes) -> None:
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        created_id = payload.get("id")
        try:
            bound = _coerce_interface_id(created_id if isinstance(created_id, int) else None)
        except TypeError:
            return
        if bound is None:
            return
        workspace = payload.get("workspace")
        try:
            coerced_workspace = _coerce_interface_id(workspace if isinstance(workspace, int) else None)
        except TypeError:
            coerced_workspace = None
        with self._condition:
            self._bound_interface_id = bound
            # Push bind onto the stream so the FE learns without reimplementing sticky policy.
            if self._events:
                _, last = self._events[-1]
                stream_payload: PreviewFileUpdate = {
                    "code": last["code"],
                    "task": last["task"],
                    "interfaceId": bound,
                    "lseUrl": last["lseUrl"],
                    "workspace": coerced_workspace if coerced_workspace is not None else last.get("workspace"),
                }
                event_id = self._next_event_id
                self._next_event_id += 1
                self._events.append((event_id, stream_payload))
                self._condition.notify_all()
        if self._on_interface_bound is not None:
            self._on_interface_bound(payload)

    def _notify_interface_updated_response(self, content: bytes) -> None:
        if self._on_interface_bound is None:
            return
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        updated_id = payload.get("id")
        if not isinstance(updated_id, int) or isinstance(updated_id, bool):
            return
        self._on_interface_bound(payload)

    def _permission_denied_detail(self, content: bytes, sent_headers: dict[str, str]) -> str:
        """Upstream 403 ``detail`` for the Save UI, or a generic message if unusable or credential-bearing."""
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            return _PERMISSION_DENIED_FALLBACK
        detail = payload.get("detail") if isinstance(payload, dict) else None
        if not isinstance(detail, str) or not detail.strip():
            return _PERMISSION_DENIED_FALLBACK
        secrets_in_headers = {
            part for value in sent_headers.values() for part in (value, *value.split()) if len(part) >= 8
        }
        if any(secret in detail for secret in secrets_in_headers):
            return _PERMISSION_DENIED_FALLBACK
        return detail

    def _bff_route_allowed(self, method: str, upstream_path: str) -> bool:
        if method == "GET" and upstream_path == "/api/workspaces/":
            return True
        with self._condition:
            bound_id = self._bound_interface_id
        if bound_id is None:
            # Create-only until a sidecar id is published or a create response binds one.
            return method == "POST" and upstream_path == "/api/interfaces/"
        if method == "PATCH":
            match = _PATCH_INTERFACE_RE.fullmatch(upstream_path)
            return match is not None and int(match.group(1)) == bound_id
        if method == "POST":
            match = _APPEND_VERSIONS_RE.fullmatch(upstream_path)
            return match is not None and int(match.group(1)) == bound_id
        return False

    def _host_handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class HostHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def end_headers(self) -> None:
                self.send_header("Content-Security-Policy", owner._host_csp())
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                super().end_headers()

            def do_GET(self) -> None:
                parsed = urlsplit(self.path)
                if parsed.path.startswith(_STATIC_MEDIA_PREFIXES):
                    self._static_media("GET", parsed.path)
                    return
                if _send_label_studio_media_redirect(self, owner.upstream_origin):
                    return
                relative = self._capability_relative(parsed.path)
                if relative is None:
                    return
                if relative == "events":
                    self._events()
                elif relative.startswith("bff/"):
                    self._proxy("GET", relative, parsed.query)
                else:
                    self._serve_local_asset(relative)

            def do_HEAD(self) -> None:
                parsed = urlsplit(self.path)
                if parsed.path.startswith(_STATIC_MEDIA_PREFIXES):
                    self._static_media("HEAD", parsed.path)
                    return
                self.send_error(HTTPStatus.FORBIDDEN)

            def do_POST(self) -> None:
                self._proxy_request("POST")

            def do_PATCH(self) -> None:
                self._proxy_request("PATCH")

            def do_OPTIONS(self) -> None:
                if self._capability_relative(urlsplit(self.path).path) is None:
                    return
                self.send_response(HTTPStatus.NO_CONTENT)
                self.send_header("Allow", "GET, POST, PATCH, OPTIONS")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _proxy_request(self, method: str) -> None:
                parsed = urlsplit(self.path)
                relative = self._capability_relative(parsed.path)
                if relative is None:
                    return
                if not relative.startswith("bff/"):
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self._proxy(method, relative, parsed.query)

            def _capability_relative(self, path: str) -> str | None:
                prefix = f"/{owner.host_capability}/"
                if not path.startswith(prefix):
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return None
                return path[len(prefix) :]

            def _serve_local_asset(self, relative: str) -> None:
                asset_relative = f"local-playground/{relative or 'index.html'}"
                if not _is_safe_asset_relative(asset_relative):
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                pure = PurePosixPath(asset_relative)
                target = (owner.asset_root / pure).resolve()
                if not target.is_relative_to(owner.asset_root) or not target.is_file():
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                content = target.read_bytes()
                content_type = _guess_content_type(target.name)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(content)

            def _static_media(self, method: str, path: str) -> None:
                fetched = owner._fetch_static_media(method, path)
                if fetched is None:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                content_type, content, content_length = fetched
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                if content_length is not None:
                    self.send_header("Content-Length", content_length)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if method == "GET":
                    self.wfile.write(content)

            def _events(self) -> None:
                try:
                    last_id = int(self.headers.get("Last-Event-ID", "0"))
                except ValueError:
                    last_id = 0
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                while True:
                    with owner._condition:
                        pending = [(event_id, data) for event_id, data in owner._events if event_id > last_id]
                        if not pending and not owner._stopping:
                            owner._condition.wait(timeout=15)
                            pending = [(event_id, data) for event_id, data in owner._events if event_id > last_id]
                        if owner._stopping and not pending:
                            return
                    try:
                        if not pending:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                        for event_id, data in pending:
                            encoded = json.dumps(data, separators=(",", ":")).encode()
                            self.wfile.write(f"id: {event_id}\nevent: file-update\ndata: ".encode() + encoded + b"\n\n")
                            self.wfile.flush()
                            last_id = event_id
                    except (BrokenPipeError, ConnectionResetError):
                        return

            def _proxy(self, method: str, relative: str, query: str) -> None:
                upstream_path = "/" + relative.removeprefix("bff/")
                if not any(
                    method == allowed_method and pattern.fullmatch(upstream_path)
                    for allowed_method, pattern in _ALLOWED_BFF_ROUTES
                ):
                    self._json_error(HTTPStatus.FORBIDDEN, "operation is not allowed by the preview gateway")
                    return
                if not owner._bff_route_allowed(method, upstream_path):
                    self._json_error(HTTPStatus.FORBIDDEN, "operation is not allowed by the preview gateway")
                    return
                if owner._auth_header_provider is None:
                    self._json_error(HTTPStatus.UNAUTHORIZED, "Label Studio authentication failed")
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._json_error(HTTPStatus.BAD_REQUEST, "invalid content length")
                    return
                if length < 0 or length > _MAX_BFF_BODY_BYTES:
                    self._json_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request body is too large")
                    return
                body = self.rfile.read(length) if length else None
                # Forward query strings only for read routes; Save mutations are path-bound.
                url = owner.upstream_origin + upstream_path
                if method == "GET" and query:
                    url += f"?{query}"
                assert owner._upstream_client is not None
                upstream_client = owner._upstream_client
                create_locked = False
                if method == "POST" and upstream_path == "/api/interfaces/":
                    with owner._condition:
                        if owner._create_in_flight:
                            self._json_error(HTTPStatus.CONFLICT, "interface create already in progress")
                            return
                        owner._create_in_flight = True
                        create_locked = True

                def send(auth_headers: dict[str, str]) -> httpx.Response:
                    headers = dict(auth_headers)
                    if body is not None:
                        headers["Content-Type"] = "application/json"
                    return upstream_client.request(method, url, content=body, headers=headers)

                provider = owner._auth_header_provider

                def auth(*, refresh: bool = False) -> dict[str, str]:
                    try:
                        return provider(refresh=refresh)
                    except httpx.HTTPError:
                        raise
                    except Exception as exc:
                        raise _AuthUnavailable from exc

                try:
                    sent_auth = auth()
                    response = send(sent_auth)
                    if response.status_code == HTTPStatus.UNAUTHORIZED:
                        # Upstream considers the token expired while the local clock does not (clock skew). A 401
                        # is returned before the view runs, so one retry (even of a create) cannot duplicate it.
                        retry_auth = auth(refresh=True)
                        if retry_auth != sent_auth:
                            sent_auth = retry_auth
                            response = send(sent_auth)
                except httpx.HTTPError:
                    if create_locked:
                        with owner._condition:
                            owner._create_in_flight = False
                    self._json_error(HTTPStatus.BAD_GATEWAY, "upstream request failed")
                    return
                except _AuthUnavailable:
                    if create_locked:
                        with owner._condition:
                            owner._create_in_flight = False
                    self._json_error(HTTPStatus.UNAUTHORIZED, "Label Studio authentication failed")
                    return
                if response.status_code in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
                    if create_locked:
                        with owner._condition:
                            owner._create_in_flight = False
                    if response.status_code == HTTPStatus.FORBIDDEN:
                        # 403 is a permission verdict (e.g. missing interfaces.author), not an auth failure.
                        self._json_error(
                            HTTPStatus.FORBIDDEN, owner._permission_denied_detail(response.content, sent_auth)
                        )
                    else:
                        self._json_error(HTTPStatus.UNAUTHORIZED, "Label Studio authentication failed")
                    return
                if HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES:
                    if method == "POST" and upstream_path == "/api/interfaces/":
                        owner._bind_interface_id_from_create_response(response.content)
                    elif (method == "POST" and _APPEND_VERSIONS_RE.fullmatch(upstream_path)) or (
                        method == "PATCH" and _PATCH_INTERFACE_RE.fullmatch(upstream_path)
                    ):
                        owner._notify_interface_updated_response(response.content)
                if create_locked:
                    with owner._condition:
                        owner._create_in_flight = False
                content_type = response.headers.get("Content-Type", "application/json")
                self.send_response(response.status_code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(response.content)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(response.content)

            def _json_error(self, status: HTTPStatus, message: str) -> None:
                body = json.dumps({"detail": message}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: Any) -> None:
                return

        return HostHandler

    def _sandbox_handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class SandboxHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urlsplit(self.path)
                prefix = f"/{owner.sandbox_capability}/"
                if not parsed.path.startswith(prefix):
                    if not _send_label_studio_media_redirect(self, owner.upstream_origin):
                        self.send_error(HTTPStatus.FORBIDDEN)
                    return
                relative = parsed.path[len(prefix) :]
                if not relative or not _is_safe_asset_relative(relative):
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                pure = PurePosixPath(relative)
                target = (owner.asset_root / "editor-standalone" / pure).resolve()
                editor_root = (owner.asset_root / "editor-standalone").resolve()
                if not target.is_relative_to(editor_root):
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                if not target.is_file() and not owner._fetch_component(relative):
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                content = target.read_bytes()
                content_type = _guess_content_type(target.name)
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                if relative == "interface-shell.html":
                    self.send_header("Content-Security-Policy", owner._sandbox_csp())
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, _format: str, *_args: Any) -> None:
                return

        return SandboxHandler

    def _fetch_component(self, relative: str) -> bool:
        """Download one Interface Components file into the active snapshot; False when it is unavailable.

        Only component paths the sandbox loads are eligible, and they are public static assets, so the
        request carries no API token. Hashed names never change content; icon chunks are re-fetched per
        snapshot, i.e. per deploy.
        """
        name = relative.removeprefix("components/")
        if not self.fetch_components or name == relative or not _COMPONENT_FILE_RE.fullmatch(name):
            return False
        assert self._upstream_client is not None
        url = f"{self.upstream_origin}/react-app/editor-standalone/{relative}"
        body = bytearray()
        try:
            with self._upstream_client.stream("GET", url, follow_redirects=False) as response:
                if response.status_code != HTTPStatus.OK:
                    return False
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > _MAX_COMPONENT_FILE_BYTES:
                        return False
        except httpx.HTTPError:
            return False
        target = self.asset_root / "editor-standalone" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
        try:
            staging.write_bytes(bytes(body))
            os.replace(staging, target)
        finally:
            staging.unlink(missing_ok=True)
        return True

    def _fetch_static_media(self, method: str, path: str) -> tuple[str, bytes, str | None] | None:
        """Fetch one public sample media file from Label Studio; None when it is unavailable.

        Like component files, these are public static assets, so the request carries no API token. Offline
        previews make no upstream requests.
        """
        if not self.fetch_components:
            return None
        prefix = next(prefix for prefix in _STATIC_MEDIA_PREFIXES if path.startswith(prefix))
        relative = unquote(path[len(prefix) :])
        if not _is_safe_asset_relative(relative):
            return None
        assert self._upstream_client is not None
        url = f"{self.upstream_origin}{prefix}{quote(relative)}"
        body = bytearray()
        try:
            with self._upstream_client.stream(method, url, follow_redirects=False) as response:
                if response.status_code != HTTPStatus.OK:
                    return None
                content_type = response.headers.get("Content-Type") or _guess_content_type(relative)
                if method == "HEAD":
                    raw_length = response.headers.get("Content-Length", "").strip()
                    content_length = raw_length if raw_length.isascii() and raw_length.isdigit() else None
                    return content_type, b"", content_length
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > _MAX_STATIC_MEDIA_BYTES:
                        return None
        except httpx.HTTPError:
            return None
        content = bytes(body)
        return content_type, content, str(len(content))

    def _sandbox_csp(self) -> str:
        return "; ".join(
            (
                "default-src 'none'",
                "script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:",
                "style-src 'self' 'unsafe-inline' blob:",
                "img-src 'self' data: blob: http: https:",
                "media-src 'self' data: blob: http: https:",
                "font-src 'self' data:",
                "worker-src blob:",
                "connect-src 'self' blob:",
                f"frame-ancestors {self.host_origin}",
            )
        )

    def _host_csp(self) -> str:
        return "; ".join(
            (
                "default-src 'none'",
                "script-src 'self' 'unsafe-eval' blob:",
                "style-src 'self' 'unsafe-inline' data: blob:",
                "img-src 'self' data: blob:",
                "media-src 'self' data: blob:",
                "font-src 'self' data:",
                "worker-src 'self' blob:",
                "connect-src 'self'",
                f"frame-src {self.sandbox_origin}",
                "object-src 'none'",
                "base-uri 'none'",
                "form-action 'none'",
                "frame-ancestors 'none'",
            )
        )
