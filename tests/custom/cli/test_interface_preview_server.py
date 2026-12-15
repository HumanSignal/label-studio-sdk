from __future__ import annotations

import json
import mimetypes
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from .preview_fakes import preview_asset_root

from label_studio_sdk._extensions.interface.preview import LocalPreviewServer


def _static_auth(headers: dict[str, str]) -> Any:
    """A provider whose refresh returns the same headers, like a legacy `Token` key."""
    return lambda *, refresh=False: dict(headers)


def _assets(tmp_path: Path) -> Path:
    return preview_asset_root(tmp_path)


def test_server_uses_host_and_sandbox_loopback_origins_with_capability_config(tmp_path: Path) -> None:
    with LocalPreviewServer(asset_root=_assets(tmp_path), upstream_origin="https://ls.example") as server:
        assert server.host_address[0] == "127.0.0.1"
        assert server.sandbox_address[0] == "127.0.0.1"
        assert server.host_address[1] != server.sandbox_address[1]
        assert server.url.startswith(f"http://127.0.0.1:{server.host_address[1]}/{server.capability}/")

        parsed = urlsplit(server.url)
        config = parse_qs(parsed.query)
        assert config["eventsPath"] == [f"/{server.capability}/events"]
        assert config["bffBasePath"] == [f"/{server.capability}/bff"]
        assert config["sandboxShellUrl"] == [server.sandbox_shell_url]
        assert config["saveEnabled"] == ["0"]
        assert urlsplit(server.sandbox_shell_url).port == server.sandbox_address[1]

        host_response = httpx.get(server.url)
        assert host_response.status_code == 200
        assert "Access-Control-Allow-Origin" not in host_response.headers
        host_csp = host_response.headers["Content-Security-Policy"]
        assert "script-src 'self' 'unsafe-eval' blob:" in host_csp
        assert "connect-src 'self'" in host_csp
        assert f"frame-src {server.sandbox_origin}" in host_csp
        assert "https://ls.example" not in host_csp
        assert host_response.headers["Referrer-Policy"] == "no-referrer"
        assert host_response.headers["X-Content-Type-Options"] == "nosniff"
        assert httpx.get(f"http://127.0.0.1:{server.host_address[1]}/wrong/").status_code == 403
        assert httpx.get(f"{server.host_origin}/{server.capability}/../secret").status_code == 403
        assert httpx.get(f"{server.host_origin}/{server.capability}/%2e%2e/secret").status_code == 404

        shell_response = httpx.get(server.sandbox_shell_url)
        assert shell_response.status_code == 200
        assert "Access-Control-Allow-Origin" not in shell_response.headers
        csp = shell_response.headers["Content-Security-Policy"]
        assert f"frame-ancestors http://127.0.0.1:{server.host_address[1]}" in csp
        assert "connect-src 'self' blob:" in csp
        assert shell_response.headers["Referrer-Policy"] == "no-referrer"
        assert httpx.get(f"http://127.0.0.1:{server.sandbox_address[1]}/wrong/interface-shell.html").status_code == 403
        assert httpx.get(f"{server.sandbox_origin}/{server.sandbox_capability}/../secret").status_code == 403
        assert httpx.get(f"{server.sandbox_origin}/{server.sandbox_capability}/%2e%2e/secret").status_code == 404


_real_guess_type = mimetypes.guess_type

_WEB_ASSET_TYPES = {
    "Figtree-Regular.ttf": "font/ttf",
    "Figtree-Regular.otf": "font/otf",
    "Figtree-Regular.woff": "font/woff",
    "Figtree-Regular.woff2": "font/woff2",
    "index.css": "text/css",
    "index.js": "text/javascript",
}


def _windows_like_guess_type(url: str, strict: bool = True) -> tuple[str | None, str | None]:
    """A mimetypes table read from a Windows registry: no font types, and `.js` mapped to text/plain."""
    suffix = Path(url).suffix.lower()
    if suffix in {".ttf", ".otf", ".woff", ".woff2"}:
        return None, None
    if suffix == ".js":
        return "text/plain", None
    return _real_guess_type(url, strict)


def test_web_assets_get_web_content_types_even_without_them_in_the_mimetypes_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assets = _assets(tmp_path)
    for name in _WEB_ASSET_TYPES:
        (assets / "local-playground" / name).write_bytes(b"asset")
        (assets / "editor-standalone" / name).write_bytes(b"asset")
    monkeypatch.setattr(mimetypes, "guess_type", _windows_like_guess_type)

    with LocalPreviewServer(asset_root=assets, upstream_origin="https://ls.example") as server:
        for name, expected in _WEB_ASSET_TYPES.items():
            host = httpx.get(f"{server.host_origin}/{server.capability}/{name}")
            sandbox = httpx.get(f"{server.sandbox_origin}/{server.sandbox_capability}/{name}")
            assert host.status_code == sandbox.status_code == 200, name
            assert host.headers["Content-Type"] == expected, name
            assert sandbox.headers["Content-Type"] == expected, name
            assert sandbox.headers["X-Content-Type-Options"] == "nosniff"


def test_sse_replays_current_file_and_publishes_updates(tmp_path: Path) -> None:
    with LocalPreviewServer(
        asset_root=_assets(tmp_path),
        upstream_origin="https://ls.example",
        auth_header_provider=_static_auth({"Authorization": "Token must-not-leak"}),
    ) as server:
        first = server.publish_file_update(
            code="first", task={"text": "one"}, interface_id=12, lse_url="https://ls.example"
        )
        server.publish_file_update(code="second", task={"text": "two"}, interface_id=None, lse_url="https://ls.example")

        with httpx.stream(
            "GET",
            f"{server.host_origin}/{server.capability}/events",
            headers={"Last-Event-ID": str(first)},
            timeout=2,
        ) as response:
            lines = response.iter_lines()
            assert response.status_code == 200
            assert next(lines) == "id: 2"
            assert next(lines) == "event: file-update"
            payload = json.loads(next(lines).removeprefix("data: "))
            # Null publish keeps the authoritative bind on the outbound stream.
            assert set(payload) <= {"code", "task", "interfaceId", "lseUrl", "workspace"}
            assert payload == {
                "code": "second",
                "task": {"text": "two"},
                "interfaceId": 12,
                "lseUrl": "https://ls.example",
                "workspace": None,
            }
            assert "must-not-leak" not in json.dumps(payload)


def test_create_bind_is_pushed_on_sse_for_fe_consumer(tmp_path: Path) -> None:
    """FE learns the bind from SSE after create — no sticky client policy required."""

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json={"id": 77, "title": "Created"}, request=request)
        return httpx.Response(200, json={"ok": True}, request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(upstream)) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=_static_auth({"Authorization": "Bearer server-secret"}),
            upstream_client=upstream_client,
        ) as server,
    ):
        server.publish_file_update(
            code="draft", task=None, interface_id=None, lse_url="https://ls.example", workspace=7
        )
        created = httpx.post(f"{server.host_origin}/{server.capability}/bff/api/interfaces/", json={"title": "Demo"})
        assert created.status_code == 201

        with httpx.stream("GET", f"{server.host_origin}/{server.capability}/events", timeout=2) as stream:
            payloads = []
            for line in stream.iter_lines():
                if line.startswith("data: "):
                    payloads.append(json.loads(line[6:]))
                    if len(payloads) >= 2:
                        break

    assert payloads[0]["interfaceId"] is None
    assert payloads[0]["code"] == "draft"
    assert payloads[0]["workspace"] == 7
    assert payloads[1] == {
        "code": "draft",
        "task": None,
        "interfaceId": 77,
        "lseUrl": "https://ls.example",
        "workspace": 7,
    }


def test_create_before_first_file_update_does_not_publish_empty_code(tmp_path: Path) -> None:
    def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"id": 77}, request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(upstream)) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=_static_auth({"Authorization": "Bearer server-secret"}),
            upstream_client=upstream_client,
        ) as server,
    ):
        created = httpx.post(f"{server.host_origin}/{server.capability}/bff/api/interfaces/", json={"title": "Demo"})
        assert created.status_code == 201

        server.publish_file_update(code="draft", task=None, interface_id=None, lse_url="https://ls.example")
        with httpx.stream("GET", f"{server.host_origin}/{server.capability}/events", timeout=2) as stream:
            lines = stream.iter_lines()
            assert next(lines) == "id: 1"
            assert next(lines) == "event: file-update"
            payload = json.loads(next(lines).removeprefix("data: "))

    assert payload["code"] == "draft"
    assert payload["interfaceId"] == 77


def test_save_bff_allowlist_auth_and_bind_durability(tmp_path: Path) -> None:
    """BFF shape allowlist, auth forwarding, create/SSE bind, and null-publish durability."""
    requests: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST" and request.url.path == "/api/interfaces/":
            return httpx.Response(
                201, json={"id": 77, "title": "Created", "url": "https://evil.example/x"}, request=request
            )
        return httpx.Response(200, json={"ok": True}, request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(upstream)) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=_static_auth({"Authorization": "Bearer server-secret"}),
            upstream_client=upstream_client,
        ) as server,
    ):
        assert parse_qs(urlsplit(server.url).query)["saveEnabled"] == ["1"]
        bff = f"{server.host_origin}/{server.capability}/bff"

        assert httpx.post(f"{bff}/api/tasks/1/", json={}).status_code == 403
        listed = httpx.get(f"{bff}/api/workspaces/")
        assert httpx.patch(f"{bff}/api/interfaces/12/", json={"title": "Demo"}).status_code == 403

        created = httpx.post(f"{bff}/api/interfaces/", json={"title": "Demo"})
        assert created.status_code == 201

        server.publish_file_update(code="changed", task=None, interface_id=None, lse_url="https://ls.example")
        assert httpx.post(f"{bff}/api/interfaces/", json={"title": "Other"}).status_code == 403
        assert httpx.patch(f"{bff}/api/interfaces/99/", json={"title": "Nope"}).status_code == 403
        updated = httpx.patch(f"{bff}/api/interfaces/77/", json={"title": "Demo"})

        server.publish_file_update(code="seeded", task=None, interface_id=12, lse_url="https://ls.example")
        assert httpx.patch(f"{bff}/api/interfaces/77/", json={"title": "stale"}).status_code == 403
        seeded = httpx.patch(f"{bff}/api/interfaces/12/", json={"title": "Seeded"})

    assert listed.status_code == 200
    assert updated.status_code == 200
    assert seeded.status_code == 200
    assert all("Access-Control-Allow-Origin" not in response.headers for response in (listed, created, updated, seeded))
    assert [request.url.path for request in requests] == [
        "/api/workspaces/",
        "/api/interfaces/",
        "/api/interfaces/77/",
        "/api/interfaces/12/",
    ]
    assert all(request.headers["Authorization"] == "Bearer server-secret" for request in requests)
    assert all("server-secret" not in response.text for response in (listed, created, updated, seeded))


def test_save_bff_rejects_oversized_bodies(tmp_path: Path) -> None:
    with LocalPreviewServer(
        asset_root=_assets(tmp_path),
        upstream_origin="https://ls.example",
        auth_header_provider=_static_auth({"Authorization": "Bearer server-secret"}),
    ) as server:
        response = httpx.post(
            f"{server.host_origin}/{server.capability}/bff/api/interfaces/",
            content=b"x" * (5 * 1024 * 1024 + 1),
            headers={"Content-Type": "application/json"},
        )
    assert response.status_code == 413


def test_publish_rejects_bool_interface_id(tmp_path: Path) -> None:
    with LocalPreviewServer(asset_root=_assets(tmp_path), upstream_origin="https://ls.example") as server:
        with pytest.raises(TypeError, match="interface_id"):
            server.publish_file_update(code="x", task=None, interface_id=True, lse_url="https://ls.example")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("method", "path", "bound_interface_id"),
    (
        ("GET", "/api/workspaces/", None),
        ("POST", "/api/interfaces/", None),
        ("PATCH", "/api/interfaces/12/", 12),
        ("POST", "/api/interfaces/12/append_versions/", 12),
    ),
)
def test_save_bff_rejects_all_requests_without_auth_headers(
    tmp_path: Path, method: str, path: str, bound_interface_id: int | None
) -> None:
    requests: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=[], request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(upstream)) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            upstream_client=upstream_client,
            bound_interface_id=bound_interface_id,
        ) as server,
    ):
        response = httpx.request(method, f"{server.host_origin}/{server.capability}/bff{path}")

    assert response.status_code == 401
    assert response.json() == {"detail": "Label Studio authentication failed"}
    assert requests == []


def test_save_bff_sanitizes_auth_failures_and_upstream_timeouts(tmp_path: Path) -> None:
    def unauthorized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": request.headers["Authorization"]}, request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(unauthorized)) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=_static_auth({"Authorization": "Bearer server-secret"}),
            upstream_client=upstream_client,
        ) as server,
    ):
        response = httpx.get(f"{server.host_origin}/{server.capability}/bff/api/workspaces/")

    assert response.status_code == 401
    assert response.json() == {"detail": "Label Studio authentication failed"}
    assert "server-secret" not in response.text

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(timeout)) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=_static_auth({"Authorization": "Bearer server-secret"}),
            upstream_client=upstream_client,
        ) as server,
    ):
        response = httpx.post(
            f"{server.host_origin}/{server.capability}/bff/api/interfaces/",
            json={"title": "Demo"},
        )

    assert response.status_code == 502
    assert response.json() == {"detail": "upstream request failed"}


def test_save_bff_surfaces_upstream_permission_denied_detail(tmp_path: Path) -> None:
    """A 403 from LSE is a permission verdict, not an auth failure: show its detail (FIT-3156)."""
    requests: list[httpx.Request] = []

    def forbidden(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            403,
            json={
                "id": "4b3c",
                "status_code": 403,
                "version": "2.37.0",
                "detail": "You do not have permission to author Interfaces.",
                "exc_info": None,
            },
            request=request,
        )

    with (
        httpx.Client(transport=httpx.MockTransport(forbidden)) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=_static_auth({"Authorization": "Bearer server-secret"}),
            upstream_client=upstream_client,
        ) as server,
    ):
        bff = f"{server.host_origin}/{server.capability}/bff"
        first = httpx.post(f"{bff}/api/interfaces/", json={"title": "Demo"})
        # The create lock is released, so a retry reaches LSE instead of a 409.
        retry = httpx.post(f"{bff}/api/interfaces/", json={"title": "Demo"})

    assert first.status_code == 403
    assert first.json() == {"detail": "You do not have permission to author Interfaces."}
    assert retry.status_code == 403
    assert len(requests) == 2


@pytest.mark.parametrize(
    "upstream_body",
    (
        {"detail": "Bearer server-secret is not allowed"},
        {"detail": {"nested": "not a string"}},
        {"no_detail": True},
        "<html>Forbidden</html>",
    ),
)
def test_save_bff_falls_back_for_unusable_permission_denied_detail(tmp_path: Path, upstream_body: Any) -> None:
    def forbidden(request: httpx.Request) -> httpx.Response:
        if isinstance(upstream_body, str):
            return httpx.Response(403, text=upstream_body, request=request)
        return httpx.Response(403, json=upstream_body, request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(forbidden)) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=_static_auth({"Authorization": "Bearer server-secret"}),
            upstream_client=upstream_client,
        ) as server,
    ):
        response = httpx.get(f"{server.host_origin}/{server.capability}/bff/api/workspaces/")

    assert response.status_code == 403
    assert response.json() == {"detail": "You do not have permission to perform this action in Label Studio."}
    assert "server-secret" not in response.text


def test_sse_waiter_receives_later_update(tmp_path: Path) -> None:
    received: dict[str, Any] = {}
    with LocalPreviewServer(asset_root=_assets(tmp_path), upstream_origin="https://ls.example") as server:

        def consume() -> None:
            with httpx.stream(
                "GET",
                f"{server.host_origin}/{server.capability}/events",
                timeout=3,
            ) as response:
                for line in response.iter_lines():
                    if line.startswith("data: "):
                        received.update(json.loads(line[6:]))
                        return

        thread = threading.Thread(target=consume)
        thread.start()
        server.publish_file_update(code="later", task=None, interface_id=None, lse_url="https://ls.example")
        thread.join(timeout=2)

    assert received["code"] == "later"
    assert received["interfaceId"] is None


# FIT-3237: Interface Components are not in the verified snapshot (1.5k files, mostly icon chunks), so the
# sandbox server fetches them on first use from the instance and keeps them inside the active snapshot.


def _component_upstream(requests: list[httpx.Request], files: dict[str, bytes] | None = None):
    files = files or {
        "/react-app/editor-standalone/components/ImageCanvas.CJxrEQ-S.js": b"export const ImageCanvas = 1;",
        "/react-app/editor-standalone/components/icons/Star.js": b"export const StarIcon = 1;",
        "/react-app/editor-standalone/components/assets/decode-audio.Cq_l2TZw.wasm": b"\0asm",
    }

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body = files.get(request.url.path)
        if body is None:
            return httpx.Response(404, content=b"missing", request=request)
        return httpx.Response(200, content=body, request=request)

    return upstream


def _component_server(tmp_path: Path, upstream, *, fetch_components: bool = True):
    client = httpx.Client(transport=httpx.MockTransport(upstream))
    server = LocalPreviewServer(
        asset_root=_assets(tmp_path),
        upstream_origin="https://ls.example",
        auth_header_provider=_static_auth({"Authorization": "Bearer server-secret"}),
        upstream_client=client,
        fetch_components=fetch_components,
    )
    return client, server


def test_sandbox_fetches_component_files_on_first_use_and_caches_them(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    client, server = _component_server(tmp_path, _component_upstream(requests))
    with client, server:
        base = f"{server.sandbox_origin}/{server.sandbox_capability}/components"
        for path, body in (
            ("ImageCanvas.CJxrEQ-S.js", b"export const ImageCanvas = 1;"),
            ("icons/Star.js", b"export const StarIcon = 1;"),
            ("assets/decode-audio.Cq_l2TZw.wasm", b"\0asm"),
        ):
            first = httpx.get(f"{base}/{path}")
            assert first.status_code == 200, path
            assert first.content == body
            assert first.headers["Cache-Control"] == "no-store"
            assert httpx.get(f"{base}/{path}").content == body

        assert httpx.get(f"{base}/assets/decode-audio.Cq_l2TZw.wasm").headers["Content-Type"] == "application/wasm"
        assert httpx.get(f"{base}/ImageCanvas.CJxrEQ-S.js").headers["Content-Type"].startswith("text/javascript")
        # One upstream request per file; the repeats were served from the snapshot.
        assert sorted(request.url.path for request in requests) == sorted(
            [
                "/react-app/editor-standalone/components/ImageCanvas.CJxrEQ-S.js",
                "/react-app/editor-standalone/components/icons/Star.js",
                "/react-app/editor-standalone/components/assets/decode-audio.Cq_l2TZw.wasm",
            ]
        )
        # Public static assets: never send the API token upstream.
        assert all("Authorization" not in request.headers for request in requests)
        cached = server.asset_root / "editor-standalone/components/ImageCanvas.CJxrEQ-S.js"
        assert cached.read_bytes() == b"export const ImageCanvas = 1;"


def test_sandbox_fetches_the_gzipped_ocr_model_component_asset(tmp_path: Path) -> None:
    # FIT-3630: DocumentCanvas OCR loads its English model from components/assets/eng.traineddata.<hash>.gz.
    requests: list[httpx.Request] = []
    model = b"\x1f\x8b\x08\x00model"
    files = {"/react-app/editor-standalone/components/assets/eng.traineddata.CYZ2qwst.gz": model}
    client, server = _component_server(tmp_path, _component_upstream(requests, files))
    with client, server:
        base = f"{server.sandbox_origin}/{server.sandbox_capability}/components"
        response = httpx.get(f"{base}/assets/eng.traineddata.CYZ2qwst.gz")
        assert response.status_code == 200
        assert response.content == model
        assert response.headers["Content-Type"] == "application/gzip"
        assert "Content-Encoding" not in response.headers


def test_sandbox_serves_components_manifest_only_from_the_snapshot(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    client, server = _component_server(
        tmp_path,
        _component_upstream(requests, {"/react-app/editor-standalone/components/manifest.json": b'{"stale": 1}'}),
    )
    with client, server:
        url = f"{server.sandbox_origin}/{server.sandbox_capability}/components/manifest.json"
        assert httpx.get(url).status_code == 404
        assert requests == []

        (server.asset_root / "editor-standalone/components").mkdir(parents=True, exist_ok=True)
        (server.asset_root / "editor-standalone/components/manifest.json").write_bytes(b'{"components": {}}')
        assert httpx.get(url).content == b'{"components": {}}'
        assert requests == []


@pytest.mark.parametrize(
    "path",
    [
        "ImageCanvas.js",  # un-hashed chunk name
        "manifest-a1b2c3d4.json",  # the hashed manifest copy is fetched by the cache, not here
        "ImageCanvas.CJxrEQ-S.html",  # unexpected extension
        "%2e%2e/%2e%2e/interface-shell.html",
        "icons/%2e%2e/ImageCanvas.CJxrEQ-S.js",
        "icons/star.js",  # icon names are PascalCase
    ],
)
def test_sandbox_rejects_unexpected_component_paths_without_fetching(tmp_path: Path, path: str) -> None:
    requests: list[httpx.Request] = []
    client, server = _component_server(tmp_path, _component_upstream(requests))
    with client, server:
        response = httpx.get(f"{server.sandbox_origin}/{server.sandbox_capability}/components/{path}")
        assert response.status_code in (403, 404)
        assert requests == []


def test_sandbox_does_not_cache_upstream_errors(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    client, server = _component_server(tmp_path, _component_upstream(requests, {}))
    with client, server:
        url = f"{server.sandbox_origin}/{server.sandbox_capability}/components/Missing.AbCdEf12.js"
        assert httpx.get(url).status_code == 404
        assert httpx.get(url).status_code == 404
        assert len(requests) == 2
        assert not (server.asset_root / "editor-standalone/components/Missing.AbCdEf12.js").exists()


def test_sandbox_offline_serves_only_cached_components(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    client, server = _component_server(tmp_path, _component_upstream(requests), fetch_components=False)
    with client, server:
        base = f"{server.sandbox_origin}/{server.sandbox_capability}/components"
        assert httpx.get(f"{base}/ImageCanvas.CJxrEQ-S.js").status_code == 404
        (server.asset_root / "editor-standalone/components").mkdir(parents=True, exist_ok=True)
        (server.asset_root / "editor-standalone/components/ImageCanvas.CJxrEQ-S.js").write_bytes(b"cached")
        assert httpx.get(f"{base}/ImageCanvas.CJxrEQ-S.js").content == b"cached"
        assert requests == []


def _static_asset_upstream(requests: list[httpx.Request]):
    files = {
        "/static/interface-agent-assets/nara-written-document-analysis.pdf": b"%PDF-1.4 sample",
        "/static/samples/sample.jpg": b"\xff\xd8jpeg",
    }

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body = files.get(request.url.path)
        if body is None:
            return httpx.Response(404, content=b"missing", request=request)
        content_type = "application/pdf" if request.url.path.endswith(".pdf") else "image/jpeg"
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={"Content-Type": content_type, "Content-Length": str(len(body))},
                request=request,
            )
        return httpx.Response(200, content=body, headers={"Content-Type": content_type}, request=request)

    return upstream


def test_host_serves_approved_sample_media_from_label_studio(tmp_path: Path) -> None:
    # The playground's fetch bridge requests `/static/interface-agent-assets/...` and `/static/samples/...`
    # on the host origin, where `connect-src 'self'` blocks cross-origin redirects.
    requests: list[httpx.Request] = []
    client, server = _component_server(tmp_path, _static_asset_upstream(requests))
    with client, server:
        pdf = httpx.get(f"{server.host_origin}/static/interface-agent-assets/nara-written-document-analysis.pdf")
        assert pdf.status_code == 200
        assert pdf.content == b"%PDF-1.4 sample"
        assert pdf.headers["Content-Type"] == "application/pdf"
        assert pdf.headers["X-Content-Type-Options"] == "nosniff"

        head = httpx.head(f"{server.host_origin}/static/interface-agent-assets/nara-written-document-analysis.pdf")
        assert head.status_code == 200
        assert head.headers["Content-Type"] == "application/pdf"
        assert head.headers["Content-Length"] == str(len(b"%PDF-1.4 sample"))
        assert head.content == b""

        image = httpx.get(f"{server.host_origin}/static/samples/sample.jpg?cache=1")
        assert image.status_code == 200
        assert image.content == b"\xff\xd8jpeg"

        assert httpx.get(f"{server.host_origin}/static/interface-agent-assets/missing.pdf").status_code == 404

        assert [str(request.url) for request in requests if request.method == "GET"] == [
            "https://ls.example/static/interface-agent-assets/nara-written-document-analysis.pdf",
            "https://ls.example/static/samples/sample.jpg",
            "https://ls.example/static/interface-agent-assets/missing.pdf",
        ]
        # Public static assets: never send the API token upstream.
        assert all("Authorization" not in request.headers for request in requests)


@pytest.mark.parametrize(
    "path",
    [
        "/static/interface-agent-assets/",
        "/static/interface-agent-assets/%2e%2e/%2e%2e/api/projects/",
        "/static/interface-agent-assets/a%5Cb.pdf",
        "/api/projects/",
    ],
)
def test_host_rejects_other_paths_without_capability_and_without_fetching(tmp_path: Path, path: str) -> None:
    requests: list[httpx.Request] = []
    client, server = _component_server(tmp_path, _static_asset_upstream(requests))
    with client, server:
        response = httpx.get(f"{server.host_origin}{path}")
        assert response.status_code in (403, 404)
        assert requests == []


def test_host_offline_does_not_fetch_sample_media(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    client, server = _component_server(tmp_path, _static_asset_upstream(requests), fetch_components=False)
    with client, server:
        url = f"{server.host_origin}/static/interface-agent-assets/nara-written-document-analysis.pdf"
        assert httpx.get(url).status_code == 404
        assert requests == []


def test_host_head_sample_media_omits_content_length_when_upstream_omits_it(tmp_path: Path) -> None:
    def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "application/pdf"}, request=request)

    client, server = _component_server(tmp_path, upstream)
    with client, server:
        head = httpx.head(f"{server.host_origin}/static/interface-agent-assets/nara-written-document-analysis.pdf")
        assert head.status_code == 200
        assert head.headers["Content-Type"] == "application/pdf"
        assert "Content-Length" not in head.headers
        assert head.content == b""


@pytest.mark.parametrize(
    ("listener", "path"),
    [
        ("sandbox", "/static/samples/opossum_snow.mp4"),
        ("sandbox", "/static/interface-agent-assets/a.png?v=2"),
        ("sandbox", "/static/other/logo.png"),
        ("sandbox", "/data/upload/12/clip.mp4"),
        ("sandbox", "/storage-data/uploaded/?filepath=upload/12/clip.mp4"),
        ("host", "/static/other/logo.png"),
        ("host", "/data/upload/12/clip.mp4"),
        ("host", "/storage-data/uploaded/?filepath=upload/12/clip.mp4"),
    ],
)
def test_root_relative_label_studio_media_redirects_to_label_studio(tmp_path: Path, listener: str, path: str) -> None:
    """Task data such as `/data/...` or `/static/...` resolves against Label Studio instead of hitting 403."""
    requests: list[httpx.Request] = []
    client, server = _component_server(tmp_path, _component_upstream(requests))
    with client, server:
        origin = server.host_origin if listener == "host" else server.sandbox_origin
        response = httpx.get(f"{origin}{path}")
        assert response.status_code == 307
        assert response.headers["Location"] == f"https://ls.example{path}"
        assert "Authorization" not in response.headers
        assert requests == []


@pytest.mark.parametrize(
    "path",
    [
        "/api/projects/",
        "/",
        "/static",
        "/static/../api/projects/",
        "/static/%2e%2e/api/projects/",
        "//evil.example/static/a.png",
        "/user/login/",
    ],
)
@pytest.mark.parametrize("listener", ["host", "sandbox"])
def test_other_paths_outside_the_capability_stay_forbidden(tmp_path: Path, listener: str, path: str) -> None:
    requests: list[httpx.Request] = []
    client, server = _component_server(tmp_path, _component_upstream(requests))
    with client, server:
        origin = server.host_origin if listener == "host" else server.sandbox_origin
        response = httpx.get(f"{origin}{path}")
        assert response.status_code == 403
        assert "Location" not in response.headers
        assert requests == []


def test_save_bff_asks_the_provider_for_headers_on_every_request(tmp_path: Path) -> None:
    """FIT-3310: headers are not fixed at startup, so a renewed access token reaches the next Save."""
    requests: list[httpx.Request] = []
    issued: list[str] = []

    def provider(*, refresh: bool = False) -> dict[str, str]:
        issued.append(f"Bearer access-{len(issued)}")
        return {"Authorization": issued[-1]}

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(201, json={"id": 88, "title": "Created"}, request=request)
        return httpx.Response(200, json=[], request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(upstream)) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=provider,
            upstream_client=upstream_client,
        ) as server,
    ):
        assert parse_qs(urlsplit(server.url).query)["saveEnabled"] == ["1"]
        bff = f"{server.host_origin}/{server.capability}/bff"
        statuses = [
            httpx.get(f"{bff}/api/workspaces/").status_code,
            httpx.post(f"{bff}/api/interfaces/", json={"title": "Demo"}).status_code,
            httpx.patch(f"{bff}/api/interfaces/88/", json={"title": "Demo"}).status_code,
        ]

    assert statuses == [200, 201, 200]
    assert (
        [r.headers["Authorization"] for r in requests]
        == issued
        == ["Bearer access-0", "Bearer access-1", "Bearer access-2"]
    )


def _skewed_provider(calls: list[bool]):
    """Provider whose cached token the server already considers expired (local clock behind)."""

    def provider(*, refresh: bool = False) -> dict[str, str]:
        calls.append(refresh)
        return {"Authorization": "Bearer fresh-access" if refresh else "Bearer server-expired"}

    return provider


def _accepts_only(valid: str, requests: list[httpx.Request]):
    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.headers.get("Authorization") != valid:
            return httpx.Response(401, json={"detail": request.headers.get("Authorization")}, request=request)
        if request.method == "POST":
            return httpx.Response(201, json={"id": 88, "title": "Created", "workspace": 3}, request=request)
        return httpx.Response(200, json={"ok": True}, request=request)

    return upstream


def test_save_bff_retries_once_with_renewed_headers_after_upstream_401(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    calls: list[bool] = []

    with (
        httpx.Client(transport=httpx.MockTransport(_accepts_only("Bearer fresh-access", requests))) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=_skewed_provider(calls),
            upstream_client=upstream_client,
        ) as server,
    ):
        bff = f"{server.host_origin}/{server.capability}/bff"
        created = httpx.post(f"{bff}/api/interfaces/", json={"title": "Demo"})
        # The create that succeeded on retry still binds the interface, so a PATCH to it is allowed.
        updated = httpx.patch(f"{bff}/api/interfaces/88/", json={"title": "Demo"})

    assert created.status_code == 201
    assert updated.status_code == 200
    assert calls == [False, True, False, True]
    assert [(r.method, r.headers["Authorization"]) for r in requests] == [
        ("POST", "Bearer server-expired"),
        ("POST", "Bearer fresh-access"),
        ("PATCH", "Bearer server-expired"),
        ("PATCH", "Bearer fresh-access"),
    ]
    assert [json.loads(r.content) for r in requests if r.method == "POST"] == [{"title": "Demo"}] * 2


def test_save_bff_reports_auth_failure_when_the_retry_is_rejected_too(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    with (
        httpx.Client(transport=httpx.MockTransport(_accepts_only("Bearer nothing", requests))) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=_skewed_provider([]),
            upstream_client=upstream_client,
        ) as server,
    ):
        bff = f"{server.host_origin}/{server.capability}/bff"
        response = httpx.post(f"{bff}/api/interfaces/", json={"title": "Demo"})
        # The create lock is released, so a later attempt reaches upstream instead of 409.
        again = httpx.post(f"{bff}/api/interfaces/", json={"title": "Demo"})

    assert response.status_code == again.status_code == 401
    assert response.json() == {"detail": "Label Studio authentication failed"}
    assert "access" not in response.text and "expired" not in response.text
    assert len(requests) == 4


def test_save_bff_does_not_retry_when_refresh_returns_the_same_headers(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []

    with (
        httpx.Client(transport=httpx.MockTransport(_accepts_only("Bearer nothing", requests))) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=_static_auth({"Authorization": "Token legacy-key"}),
            upstream_client=upstream_client,
        ) as server,
    ):
        response = httpx.get(f"{server.host_origin}/{server.capability}/bff/api/workspaces/")

    assert response.status_code == 401
    assert len(requests) == 1


@pytest.mark.parametrize("fail_on_refresh", [False, True], ids=["first-call", "retry"])
def test_save_bff_reports_auth_failure_when_the_provider_fails(tmp_path: Path, fail_on_refresh: bool) -> None:
    """A revoked or expired PAT makes the provider raise; Save reports it instead of dropping the connection."""
    requests: list[httpx.Request] = []

    def provider(*, refresh: bool = False) -> dict[str, str]:
        if refresh or not fail_on_refresh:
            raise ValueError("API key has expired. Please obtain a new refresh token.")
        return {"Authorization": "Bearer server-expired"}

    with (
        httpx.Client(transport=httpx.MockTransport(_accepts_only("Bearer nothing", requests))) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=provider,
            upstream_client=upstream_client,
        ) as server,
    ):
        bff = f"{server.host_origin}/{server.capability}/bff"
        response = httpx.post(f"{bff}/api/interfaces/", json={"title": "Demo"})
        again = httpx.post(f"{bff}/api/interfaces/", json={"title": "Demo"})

    assert response.status_code == again.status_code == 401
    assert response.json() == {"detail": "Label Studio authentication failed"}
    assert len(requests) == (2 if fail_on_refresh else 0)


def test_save_bff_permission_detail_scrubs_the_provided_token(tmp_path: Path) -> None:
    def forbidden(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": f"denied for {request.headers['Authorization']}"}, request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(forbidden)) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=lambda *, refresh=False: {"Authorization": "Bearer provided-secret-token"},
            upstream_client=upstream_client,
        ) as server,
    ):
        response = httpx.post(f"{server.host_origin}/{server.capability}/bff/api/interfaces/", json={"title": "x"})

    assert response.status_code == 403
    assert "provided-secret-token" not in response.text


def test_save_bff_allows_append_versions_only_for_bound_interface(tmp_path: Path) -> None:
    """FIT-3946: Local Playground Update appends a new version via BFF for the bound interface only."""
    requests: list[httpx.Request] = []
    bound_payloads: list[dict[str, Any]] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST" and request.url.path == "/api/interfaces/":
            return httpx.Response(
                201,
                json={"id": 77, "title": "Created", "workspace": 5, "versions": [{"id": 0}]},
                request=request,
            )
        if request.method == "POST" and request.url.path == "/api/interfaces/77/append_versions/":
            return httpx.Response(
                200,
                json={"id": 77, "title": "Updated", "workspace": 5, "versions": [{"id": 0}, {"id": 1}]},
                request=request,
            )
        return httpx.Response(200, json={"ok": True}, request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(upstream)) as upstream_client,
        LocalPreviewServer(
            asset_root=_assets(tmp_path),
            upstream_origin="https://ls.example",
            auth_header_provider=_static_auth({"Authorization": "Bearer server-secret"}),
            upstream_client=upstream_client,
            on_interface_bound=bound_payloads.append,
        ) as server,
    ):
        bff = f"{server.host_origin}/{server.capability}/bff"

        # Before binding, append_versions is forbidden
        assert httpx.post(f"{bff}/api/interfaces/77/append_versions/", json={"versions": []}).status_code == 403

        # Bind via create
        created = httpx.post(f"{bff}/api/interfaces/", json={"title": "Created"})
        assert created.status_code == 201

        # Other interface IDs stay forbidden
        assert httpx.post(f"{bff}/api/interfaces/99/append_versions/", json={"versions": []}).status_code == 403

        # Bound interface append_versions succeeds and notifies binding callback
        appended = httpx.post(
            f"{bff}/api/interfaces/77/append_versions/",
            json={"code": "v2", "compiled": "c2", "versions": [{"code": "v2", "compiled": "c2"}]},
        )

    assert appended.status_code == 200
    assert appended.json()["versions"] == [{"id": 0}, {"id": 1}]
    assert [r.url.path for r in requests] == ["/api/interfaces/", "/api/interfaces/77/append_versions/"]
    assert all(r.headers["Authorization"] == "Bearer server-secret" for r in requests)
    assert len(bound_payloads) == 2
    assert bound_payloads[1]["versions"] == [{"id": 0}, {"id": 1}]
