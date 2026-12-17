from __future__ import annotations

import hashlib
import json
import ntpath
import os
import re
import shutil
import subprocess
import sys
import uuid
import webbrowser
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import appdirs
import httpx
import typer
from ...core.api_error import ApiError
from .preview import (
    PROTOCOL_VERSION,
    InvalidPreviewManifestError,
    LocalPreviewServer,
    PreviewAssetCache,
    PreviewCacheError,
    ProtocolMismatchError,
    ScenarioBundleError,
    screen_uses_interface_components,
    serve_scenario_editor_bundle,
)
from .preview.server import AuthHeaderProvider

# Raised while getting an access token: rejected or expired token, network failure, malformed response.
_AUTH_ERRORS = (ApiError, httpx.HTTPError, ValueError)
SIDECAR_SUFFIX = ".ls-interface.json"
DEFAULT_BASE_URL = "https://app.humansignal.com"
VALIDATOR_PACKAGE = "label_studio_sdk._extensions.interface.validator"
VALIDATOR_ASSETS = (
    "package.json",
    "package-lock.json",
    "interface-components-shim.mjs",
    "interface-validation.mjs",
    "screen-ds-lint.mjs",
    "validate.mjs",
    "scenario-runner.mjs",
)
INTERFACE_FILE_CANDIDATES = ("Screen.jsx", "Interface.jsx", "interface.jsx", "index.jsx")
TASK_FILE_CANDIDATES = ("task.json", "sample.json", "example-task.json", "example_task.json")
SCENARIO_FILE_CANDIDATES = ("scenarios.js", "scenario.js")
PARAMS_FILE_CANDIDATES = ("params.json", "parameters.json")

app = typer.Typer(
    help="Develop Label Studio custom interfaces.",
    context_settings={"help_option_names": ["--help"]},
)


@dataclass
class SyncResult:
    interface_id: int
    title: str
    status: str
    base_url: str
    source_hash: str
    source_version: int | None = None
    workspace_id: int | None = None

    @property
    def interface_url(self) -> str:
        return f"{self.base_url}/interfaces/{self.interface_id}/overview"


def _is_record(value: Any) -> bool:
    return isinstance(value, dict)


def _context_obj(ctx: typer.Context | None) -> dict[str, Any]:
    current = ctx
    while current is not None:
        if isinstance(current.obj, dict):
            return current.obj
        current = current.parent
    return {}


def _resolve_base_url(ctx: typer.Context | None, explicit: str | None = None) -> str:
    ctx_obj = _context_obj(ctx)
    return (
        explicit or ctx_obj.get("base_url") or os.getenv("LABEL_STUDIO_URL") or os.getenv("LS_URL") or DEFAULT_BASE_URL
    ).rstrip("/")


def _explicit_base_url(ctx: typer.Context | None, explicit: str | None = None) -> str | None:
    ctx_obj = _context_obj(ctx)
    raw = explicit or ctx_obj.get("base_url") or os.getenv("LABEL_STUDIO_URL") or os.getenv("LS_URL")
    return raw.rstrip("/") if isinstance(raw, str) and raw.strip() else None


def _resolve_token(ctx: typer.Context | None, explicit: str | None = None) -> str | None:
    ctx_obj = _context_obj(ctx)
    return explicit or ctx_obj.get("api_key") or os.getenv("LABEL_STUDIO_API_KEY")


def _auth_header_provider(token: str, base_url: str) -> AuthHeaderProvider:
    """Auth headers from the SDK client, the same token handling every other SDK command uses.

    A personal access token is exchanged for an access token that is renewed before it expires, so a
    long-running preview keeps working (FIT-3310). Raises ``ApiError`` for an expired personal access token.
    """
    from label_studio_sdk import LabelStudio

    return LabelStudio(api_key=token, base_url=base_url).get_auth_headers


def _report_auth_error(exc: Exception) -> None:
    if isinstance(exc, ApiError):
        detail = exc.body.get("detail", exc.body) if isinstance(exc.body, dict) else exc.body
        typer.echo(f"error: Label Studio authentication failed (HTTP {exc.status_code}): {detail}", err=True)
    else:
        typer.echo(f"error: could not get a Label Studio access token: {exc}", err=True)


def _auth_headers(token: str, *, base_url: str) -> dict[str, str]:
    try:
        return _auth_header_provider(token, base_url)()
    except _AUTH_ERRORS as exc:
        _report_auth_error(exc)
        raise typer.Exit(code=1) from None


def _load_json_file(path: Path | None, *, label: str) -> Any:
    if path is None:
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        typer.echo(f"error: could not read {label} {path}: {exc}", err=True)
        raise typer.Exit(code=2) from None
    except json.JSONDecodeError as exc:
        typer.echo(f"error: {label} is not valid JSON: {exc}", err=True)
        raise typer.Exit(code=2) from None


_LOCAL_MEDIA_SUFFIXES = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".svg",
    ".mp4",
    ".webm",
    ".mov",
    ".mp3",
    ".wav",
    ".pdf",
)


def _looks_like_unresolved_local_media(value: str) -> bool:
    if not value or value.startswith(("http://", "https://", "data:")):
        return False
    lower = value.lower()
    return any(lower.endswith(suffix) for suffix in _LOCAL_MEDIA_SUFFIXES)


def _warn_unresolved_local_media_in_task(task: dict[str, Any], base_url: str | None = None) -> None:
    base = (base_url or "").rstrip("/")
    for key, value in task.items():
        if isinstance(value, str) and _looks_like_unresolved_local_media(value):
            if base and value.startswith("/static/"):
                suggestion = f"{base}/{value.lstrip('/')}"
            else:
                suggestion = f"{base or 'https://<label-studio-host>'}/static/interface-agent-assets/..."
            typer.echo(
                f"warning: task field {key!r} references local media {value!r} but the file was not found "
                f"next to task.json or the interface bundle. Copy the file into the bundle folder or use an "
                f"absolute URL such as {suggestion} so preview can load it.",
                err=True,
            )


def _collapse_label_studio_url_slashes(data: Any, base_url: str | None) -> Any:
    """Collapse `//` path prefixes in task URLs on the Label Studio origin.

    A task URL built as `<LABEL_STUDIO_URL>/static/...` from a base with a trailing slash requests
    `//static/...`, which Label Studio rejects with 403. Other hosts are left as is, so signed
    storage URLs keep their exact path.
    """
    if not base_url:
        return data
    base = urlsplit(base_url)
    if base.scheme not in ("http", "https") or not base.netloc:
        return data
    origin = (base.scheme.lower(), base.netloc.lower())

    def visit(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: visit(v) for k, v in value.items()}
        if isinstance(value, list):
            return [visit(v) for v in value]
        if not isinstance(value, str) or "//" not in value:
            return value
        try:
            parts = urlsplit(value)
        except ValueError:
            return value
        if (parts.scheme.lower(), parts.netloc.lower()) != origin or not parts.path.startswith("//"):
            return value
        return urlunsplit(parts._replace(path="/" + parts.path.lstrip("/")))

    return visit(data)


def _resolve_local_paths(data: Any, base_dirs: list[Path]) -> Any:
    if isinstance(data, dict):
        return {k: _resolve_local_paths(v, base_dirs) for k, v in data.items()}
    if isinstance(data, list):
        return [_resolve_local_paths(x, base_dirs) for x in data]
    if isinstance(data, str):
        if data.startswith(("http://", "https://", "data:")):
            return data
        if not data or "\x00" in data:
            return data
        try:
            p = Path(data)
            for base_dir in base_dirs:
                resolved_p = p if p.is_absolute() else base_dir / p
                if resolved_p.is_file():
                    import base64
                    import mimetypes

                    mime, _ = mimetypes.guess_type(str(resolved_p))
                    if not mime:
                        mime = "application/octet-stream"
                    content = resolved_p.read_bytes()
                    if len(content) > 50 * 1024 * 1024:
                        typer.echo(
                            f"warning: file {resolved_p} is too large to embed (>50MB), skipping base64 encoding",
                            err=True,
                        )
                        return data
                    encoded = base64.b64encode(content).decode("utf-8")
                    typer.echo(f"  embedded local file: {resolved_p} ({mime})")
                    return f"data:{mime};base64,{encoded}"
        except Exception:
            pass
    return data


def _task_base_dirs(task_path: Path | None) -> list[Path]:
    base_dirs = [Path.cwd()]
    if task_path is not None:
        base_dirs.insert(0, task_path.parent)
    return base_dirs


def _local_path_candidates(data: Any, base_dirs: list[Path]) -> set[Path]:
    """Every file a task string could embed via `_resolve_local_paths`, whether or not it exists yet."""
    if isinstance(data, dict):
        return set().union(*(_local_path_candidates(v, base_dirs) for v in data.values()))
    if isinstance(data, list):
        return set().union(*(_local_path_candidates(x, base_dirs) for x in data))
    if not isinstance(data, str) or not data or "\x00" in data or "\n" in data:
        return set()
    if data.startswith(("http://", "https://", "data:")):
        return set()
    try:
        p = Path(data)
        if not p.suffix:
            return set()
        return {(p if p.is_absolute() else base_dir / p).resolve() for base_dir in base_dirs}
    except (OSError, ValueError, RuntimeError):
        return set()


def _task_local_file_refs(task_path: Path | None) -> set[Path]:
    """Local media a task references, so preview re-embeds it when the file appears or changes (FIT-2986)."""
    if task_path is None:
        return set()
    try:
        raw = json.loads(task_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return _local_path_candidates(raw, _task_base_dirs(task_path))


def _task_hash(task: dict[str, Any] | None) -> str | None:
    if task is None:
        return None
    return hashlib.sha256(json.dumps(task, sort_keys=True).encode("utf-8")).hexdigest()


def _warn_local_media_in_synced_task(task: dict[str, Any], base_url: str | None = None) -> None:
    base = (base_url or "").rstrip("/")
    for key, value in task.items():
        if isinstance(value, str) and _looks_like_unresolved_local_media(value):
            typer.echo(
                f"warning: task field {key!r} references local media {value!r}. Sample data saved to Label Studio "
                f"keeps the value as written, so it will not load there. Use an absolute URL such as "
                f"{base or 'https://<label-studio-host>'}/static/interface-agent-assets/... instead.",
                err=True,
            )


def _load_task(
    task_path: Path | None, base_url: str | None = None, *, embed_local_files: bool = True
) -> dict[str, Any] | None:
    """Load task.json. Local preview inlines local media as data URIs; synced sample data keeps values as written."""
    task = _load_json_file(task_path, label="task file")
    if task is not None and not isinstance(task, dict):
        typer.echo("error: --task must decode to a JSON object", err=True)
        raise typer.Exit(code=2)
    if task is not None:
        task = _collapse_label_studio_url_slashes(task, base_url)
        if embed_local_files:
            task = _resolve_local_paths(task, _task_base_dirs(task_path))
            _warn_unresolved_local_media_in_task(task, base_url)
        else:
            _warn_local_media_in_synced_task(task, base_url)
    return task


def _load_scenarios(scenario_path: Path | None) -> str | None:
    if scenario_path is None:
        return None
    try:
        return scenario_path.read_text(encoding="utf-8").rstrip()
    except (OSError, UnicodeDecodeError) as exc:
        typer.echo(f"error: could not read scenarios file {scenario_path}: {exc}", err=True)
        raise typer.Exit(code=2) from None


def _resolve_bundle_file(
    bundle: Path,
    explicit: Path | None,
    candidates: tuple[str, ...],
) -> Path | None:
    if explicit is not None or not bundle.is_dir():
        return explicit
    for name in candidates:
        candidate = bundle / name
        if candidate.is_file():
            return candidate
    return None


def _resolve_interface_file(path: Path) -> Path:
    if path.is_file():
        return path
    if not path.is_dir():
        typer.echo(f"error: interface path does not exist: {path}", err=True)
        raise typer.Exit(code=2)

    for name in INTERFACE_FILE_CANDIDATES:
        candidate = path / name
        if candidate.is_file():
            return candidate

    jsx_files = sorted(candidate for candidate in path.glob("*.jsx") if candidate.is_file())
    if len(jsx_files) == 1:
        return jsx_files[0]
    if jsx_files:
        names = ", ".join(candidate.name for candidate in jsx_files)
        expected = ", ".join(INTERFACE_FILE_CANDIDATES)
        typer.echo(
            f"error: multiple JSX files in {path}: {names}. Rename one to one of: {expected}",
            err=True,
        )
        raise typer.Exit(code=2)

    expected = ", ".join(INTERFACE_FILE_CANDIDATES)
    typer.echo(f"error: no interface file found in {path}. Expected one of: {expected}", err=True)
    raise typer.Exit(code=2)


def _validator_cache_dir() -> Path:
    return Path(appdirs.user_cache_dir("label-studio-sdk", "HumanSignal")) / "interface-validator"


def _copy_asset_if_needed(source: resources.abc.Traversable, target: Path) -> bool:
    data = source.read_bytes()
    if target.exists() and target.read_bytes() == data:
        return False
    target.write_bytes(data)
    return True


def _ensure_validator_assets(cache_dir: Path) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    package_files = resources.files(VALIDATOR_PACKAGE)
    changed = False
    for name in VALIDATOR_ASSETS:
        changed = _copy_asset_if_needed(package_files.joinpath(name), cache_dir / name) or changed
    if changed and (cache_dir / "node_modules").exists():
        shutil.rmtree(cache_dir / "node_modules")


_WINDOWS_DIRECT_EXEC_SUFFIXES = (".exe", ".com", ".cmd", ".bat")


def _resolve_executable(name: str) -> str | None:
    """Resolve an executable on PATH for ``subprocess.run(..., shell=False)``.

    On Windows, ``CreateProcess`` does not search ``PATHEXT`` for bare command names, so
    ``subprocess.run(["npm", ...])`` raises ``FileNotFoundError`` for ``npm.cmd``. Passing the
    resolved path lets ``CreateProcess`` launch ``.exe``/``.com``/``.cmd``/``.bat`` directly
    without ``shell=True``.
    """
    resolved = shutil.which(name)
    if sys.platform != "win32":
        return resolved

    if resolved is not None:
        base, ext = ntpath.splitext(resolved)
        if ext.lower() in _WINDOWS_DIRECT_EXEC_SUFFIXES:
            return resolved
        for suffix in _WINDOWS_DIRECT_EXEC_SUFFIXES:
            candidate = f"{base}{suffix}"
            if os.path.isfile(candidate):
                return candidate

    for suffix in _WINDOWS_DIRECT_EXEC_SUFFIXES:
        candidate = shutil.which(f"{name}{suffix}")
        if candidate is not None:
            return candidate

    return resolved


def _run_tool(args: list[str], *, label: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` that turns a launch failure into a CLI error instead of an OSError traceback.

    On Windows a command can resolve to a file ``CreateProcess`` cannot start (for example the
    extensionless POSIX ``npm`` script in the Node.js folder: ``WinError 193``).
    """
    try:
        return subprocess.run(args, **kwargs)
    except OSError as exc:
        typer.echo(f"error: could not launch {label} ({args[0]}): {exc}", err=True)
        raise typer.Exit(code=2) from None


def _ensure_validator_ready(*, require_scenario: bool = False) -> Path:
    node_bin = _resolve_executable("node")
    if node_bin is None:
        typer.echo("error: `node` is required for interface validation. Install Node.js, then retry.", err=True)
        raise typer.Exit(code=2)

    cache_dir = _validator_cache_dir()
    _ensure_validator_assets(cache_dir)

    required_deps = ["sucrase"]
    if require_scenario:
        required_deps.extend(["playwright", "react", "react-dom"])
    missing = [dep for dep in required_deps if not (cache_dir / "node_modules" / dep).exists()]
    if missing:
        npm_bin = _resolve_executable("npm")
        if npm_bin is None:
            typer.echo("error: `npm` is required to install validator dependencies.", err=True)
            raise typer.Exit(code=2)
        typer.echo(f"installing interface validator deps (one-time): {', '.join(missing)}", err=True)
        result = _run_tool(
            [npm_bin, "install", "--silent", "--no-audit", "--no-fund"],
            cwd=cache_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            label="npm",
        )
        if result.returncode != 0:
            detail = "\n".join(part.strip() for part in (result.stderr, result.stdout) if part and part.strip())
            typer.echo(f"npm install failed:\n{detail}", err=True)
            raise typer.Exit(code=2)
    if require_scenario:
        probe = _run_tool(
            [
                node_bin,
                "--input-type=module",
                "-e",
                "import fs from 'node:fs'; import { chromium } from 'playwright'; process.exit(fs.existsSync(chromium.executablePath()) ? 0 : 1);",
            ],
            cwd=cache_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            label="node",
        )
        if probe.returncode != 0:
            npx = _resolve_executable("npx")
            if npx is None:
                typer.echo("error: `npx` is required to install Playwright Chromium.", err=True)
                raise typer.Exit(code=2)
            typer.echo("installing Playwright Chromium for scenario validation (one-time)...", err=True)
            pw_install = _run_tool(
                [npx, "playwright", "install", "chromium"],
                cwd=cache_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                label="npx",
            )
            if pw_install.returncode != 0:
                detail = "\n".join(
                    part.strip() for part in (pw_install.stderr, pw_install.stdout) if part and part.strip()
                )
                typer.echo(f"playwright install chromium failed:\n{detail}", err=True)
                raise typer.Exit(code=2)
    return cache_dir


def _run_node_json(
    args: list[str],
    *,
    timeout: int,
    timeout_label: str,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    env = None
    if extra_env:
        env = dict(os.environ)
        env.update(extra_env)
    try:
        result = _run_tool(
            args,
            label=timeout_label,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        typer.echo(f"error: {timeout_label} timed out after {timeout}s", err=True)
        raise typer.Exit(code=2) from None

    if not result.stdout.strip():
        typer.echo(f"error: {timeout_label} returned no output", err=True)
        if result.stderr:
            typer.echo(result.stderr, err=True)
        raise typer.Exit(code=2)

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        typer.echo(f"error: {timeout_label} returned invalid JSON: {exc}", err=True)
        if result.stdout:
            typer.echo(result.stdout, err=True)
        if result.stderr:
            typer.echo(result.stderr, err=True)
        raise typer.Exit(code=2) from None


def _run_validator(file: Path, *, quality: bool = False) -> dict[str, Any]:
    cache_dir = _ensure_validator_ready()
    node_bin = _resolve_executable("node") or "node"
    args = [node_bin, str(cache_dir / "validate.mjs"), str(file.resolve())]
    if quality:
        args.append("--quality")
    return _run_node_json(
        args,
        timeout=15,
        timeout_label="validator",
    )


def _has_cli_pinned_base_url(ctx: typer.Context | None, lse_url: str | None) -> bool:
    if lse_url and lse_url.strip():
        return True
    cur = ctx
    saw_base_url_param = False
    while cur is not None:
        get_source = getattr(cur, "get_parameter_source", None)
        if callable(get_source):
            for param_name in ("lse_url", "base_url"):
                source = get_source(param_name)
                if source is not None:
                    if param_name == "base_url":
                        saw_base_url_param = True
                    if getattr(source, "name", None) == "COMMANDLINE":
                        return True
        cur = getattr(cur, "parent", None)
    ctx_base = _context_obj(ctx).get("base_url")
    return bool(not saw_base_url_param and isinstance(ctx_base, str) and ctx_base.strip())


def _run_scenarios(
    file: Path,
    scenario: Path,
    *,
    ctx: typer.Context | None = None,
    lse_url: str | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    if scenario.suffix != ".js":
        typer.echo(f"error: --scenario expects a .js scenario module, got {scenario}", err=True)
        raise typer.Exit(code=2)
    cache_dir = _ensure_validator_ready(require_scenario=True)
    source = file.read_text(encoding="utf-8")
    node_bin = _resolve_executable("node") or "node"
    cmd = [node_bin, str(cache_dir / "scenario-runner.mjs"), str(file.resolve()), str(scenario.resolve())]

    if not screen_uses_interface_components(source):
        return _run_node_json(cmd, timeout=120, timeout_label="scenario runner")

    pinned_cli_url = _has_cli_pinned_base_url(ctx, lse_url)
    explicit_base = _explicit_base_url(ctx, lse_url)
    resolved_token = _resolve_token(ctx, token)
    auth_headers: dict[str, str] | None = None
    auth_error: Exception | None = None
    if explicit_base and resolved_token:
        try:
            auth_headers = _auth_header_provider(resolved_token, explicit_base)()
        except _AUTH_ERRORS as exc:
            auth_headers = None
            auth_error = exc

    try:
        with serve_scenario_editor_bundle(
            explicit_base_url=explicit_base,
            auth_headers=auth_headers,
            allow_cross_origin_cache_fallback=not pinned_cli_url,
        ) as bundle_url:
            return _run_node_json(
                cmd,
                timeout=120,
                timeout_label="scenario runner",
                extra_env={"LS_INTERFACE_EDITOR_BUNDLE_URL": bundle_url},
            )
    except ScenarioBundleError as exc:
        message = (
            f"Authentication failed for {explicit_base} while resolving the editor-standalone bundle: {auth_error}"
            if auth_error is not None
            else str(exc)
        )
        return {
            "ok": False,
            "file": str(file.resolve()),
            "scenarioFile": str(scenario.resolve()),
            "errors": [{"stage": "scenario", "message": message}],
            "warnings": [],
            "scenarios": [],
        }


def _print_static_report(file: Path, report: dict[str, Any], *, overall_ok: bool) -> None:
    if overall_ok:
        typer.echo(typer.style(f"OK {file.name} valid", fg=typer.colors.GREEN, bold=True))
    else:
        typer.echo(typer.style(f"FAIL {file.name} invalid", fg=typer.colors.RED, bold=True))

    for entry in report.get("errors") or []:
        line = f"  error [{entry.get('stage', '?')}]: {entry.get('message', '')}"
        typer.echo(typer.style(line, fg=typer.colors.RED), err=True)
    for entry in report.get("warnings") or []:
        line = f"  warn  [{entry.get('stage', '?')}]: {entry.get('message', '')}"
        typer.echo(typer.style(line, fg=typer.colors.YELLOW))

    exports = report.get("exports") or []
    if exports:
        typer.echo(f"  exports: {', '.join(exports)}")
    metadata = report.get("metadata") or {}
    if metadata.get("specVersion"):
        typer.echo(f"  specVersion: {metadata['specVersion']}")
    quality = report.get("quality")
    if isinstance(quality, dict):
        _print_quality_report(quality)


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _print_quality_report(quality: dict[str, Any]) -> None:
    """FIT-3587 findings: contract errors to fix, then style warnings a user's explicit request may override."""
    errors = [finding for finding in quality.get("errors") or [] if isinstance(finding, dict)]
    warnings = [finding for finding in quality.get("warnings") or [] if isinstance(finding, dict)]
    typer.echo(
        f"  quality: {_plural(len(errors), 'contract error')}, {_plural(len(warnings), 'style warning')}"
    )
    for finding in errors:
        line = f"  error [contract/{finding.get('rule', '?')}] line {finding.get('line', '?')}: {finding.get('message', '')}"
        if finding.get("fix"):
            line += f" Fix: {finding['fix']}."
        typer.echo(typer.style(line, fg=typer.colors.RED), err=True)
    for finding in warnings:
        line = f"  warn  [style/{finding.get('rule', '?')}] line {finding.get('line', '?')}: {finding.get('message', '')}"
        if finding.get("fix"):
            line += f" Fix: {finding['fix']}."
        typer.echo(typer.style(line, fg=typer.colors.YELLOW))


_STEP_MARKERS = {
    "passed": ("ok  ", typer.colors.GREEN),
    "failed": ("FAIL", typer.colors.RED),
    "skipped": ("skip", typer.colors.YELLOW),
    "not-reached": ("--  ", typer.colors.BRIGHT_BLACK),
}


def _print_scenario_steps(scenario: dict[str, Any]) -> None:
    """Prints the step trail with each failure at the boundary it happened on."""
    steps = scenario.get("steps") or []
    if not steps:
        return
    errors = [error for error in scenario.get("errors") or [] if isinstance(error, dict)]
    for index, step in enumerate(steps, start=1):
        for error in errors:
            if error.get("stepKey") != step.get("key"):
                continue
            line = f"        error [{error.get('stage', 'scenario')}]: {error.get('message', '')}"
            typer.echo(typer.style(line, fg=typer.colors.RED), err=True)
        marker, color = _STEP_MARKERS.get(step.get("status", "not-reached"), ("?   ", typer.colors.WHITE))
        label = step.get("label") or step.get("template") or step.get("key", "")
        typer.echo(typer.style(f"      {marker} {index}. {label}", fg=color))


def _print_scenario_report(report: dict[str, Any]) -> None:
    scenario_count = len(report.get("scenarios") or [])
    if scenario_count:
        typer.echo(f"  scenarios: {scenario_count}")
    for entry in report.get("errors") or []:
        line = f"  error [{entry.get('stage', 'scenario')}]: {entry.get('message', '')}"
        typer.echo(typer.style(line, fg=typer.colors.RED), err=True)
    for scenario in report.get("scenarios") or []:
        name = scenario.get("name") or "<unnamed>"
        color = typer.colors.GREEN if scenario.get("ok") else typer.colors.RED
        steps = scenario.get("steps") or []
        failed_at = next((index for index, step in enumerate(steps, start=1) if step.get("status") == "failed"), None)
        summary = f" (failed at step {failed_at} of {len(steps)})" if failed_at else ""
        typer.echo(typer.style(f"    {'OK' if scenario.get('ok') else 'FAIL'} {name}{summary}", fg=color))
        _print_scenario_steps(scenario)
        step_keys = {step.get("key") for step in steps}
        for error in scenario.get("errors") or []:
            stage = error.get("stage", "scenario") if isinstance(error, dict) else "scenario"
            message = error.get("message", "") if isinstance(error, dict) else str(error)
            # Errors tied to a step were already printed next to it.
            if isinstance(error, dict) and error.get("stepKey") in step_keys:
                continue
            typer.echo(typer.style(f"      error [{stage}]: {message}", fg=typer.colors.RED), err=True)
        for warning in scenario.get("warnings") or []:
            stage = warning.get("stage", "scenario") if isinstance(warning, dict) else "scenario"
            message = warning.get("message", "") if isinstance(warning, dict) else str(warning)
            typer.echo(typer.style(f"      warn  [{stage}]: {message}", fg=typer.colors.YELLOW))


def _default_title(file: Path) -> str:
    parts = re.split(r"[-_\s]+", file.stem)
    return " ".join(part.capitalize() for part in parts if part) or file.stem


def _sidecar_path(file: Path) -> Path:
    return file.with_name(file.name + SIDECAR_SUFFIX)


def _read_sidecar(file: Path) -> dict[str, Any]:
    sidecar = _sidecar_path(file)
    if not sidecar.exists():
        return {}
    try:
        return json.loads(sidecar.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        typer.echo(f"error: sidecar {sidecar.name} is not valid JSON: {exc}", err=True)
        raise typer.Exit(code=2) from None


def _write_sidecar(file: Path, data: dict[str, Any]) -> Path:
    sidecar = _sidecar_path(file)
    sidecar.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return sidecar


def _sidecar_interface_id_for_origin(file: Path, base: str) -> int | None:
    sidecar_entry = _read_sidecar(file).get(base)
    sidecar_interface_id = sidecar_entry.get("interface_id") if _is_record(sidecar_entry) else None
    if isinstance(sidecar_interface_id, int) and not isinstance(sidecar_interface_id, bool):
        return sidecar_interface_id
    return None


def _sidecar_workspace_for_origin(file: Path, base: str) -> int | None:
    sidecar_entry = _read_sidecar(file).get(base)
    workspace = sidecar_entry.get("workspace") if _is_record(sidecar_entry) else None
    if isinstance(workspace, int) and not isinstance(workspace, bool):
        return workspace
    return None


def _persist_preview_binding(file: Path, base: str, payload: dict[str, Any]) -> None:
    interface_id = payload.get("id")
    if not isinstance(interface_id, int) or isinstance(interface_id, bool):
        return
    sidecar = _read_sidecar(file)
    sidecar = sidecar if isinstance(sidecar, dict) else {}
    existing = sidecar.get(base)
    entry = dict(existing) if _is_record(existing) else {}
    entry["interface_id"] = interface_id
    if isinstance(payload.get("title"), str):
        entry["title"] = payload["title"]
    workspace = payload.get("workspace")
    if workspace is None or (isinstance(workspace, int) and not isinstance(workspace, bool)):
        entry["workspace"] = workspace
    versions = payload.get("versions")
    if isinstance(versions, list):
        latest_version = _latest_version_id([version for version in versions if _is_record(version)])
        if latest_version is not None:
            entry["source_version"] = latest_version
    if _is_record(payload.get("metadata")) or isinstance(payload.get("code"), str):
        entry["use_interface_components"] = _saved_component_setting(
            payload.get("metadata"),
            None,
            payload.get("code") if isinstance(payload.get("code"), str) else None,
        )
    sidecar[base] = entry
    _write_sidecar(file, sidecar)


def _resolve_workspace(
    client: httpx.Client,
    base: str,
    workspace_id: int | None,
    workspace_title: str | None,
) -> int | None:
    if workspace_id is not None:
        return workspace_id
    if not workspace_title:
        return None
    resp = client.get(f"{base}/api/workspaces/")
    resp.raise_for_status()
    workspaces = resp.json()
    items = workspaces.get("results", workspaces) if isinstance(workspaces, dict) else workspaces
    matches = [workspace for workspace in items if workspace.get("title") == workspace_title]
    if not matches:
        typer.echo(f'error: no workspace with title "{workspace_title}"', err=True)
        raise typer.Exit(code=2)
    if len(matches) > 1:
        ids = ", ".join(str(workspace.get("id")) for workspace in matches)
        typer.echo(
            f'error: multiple workspaces titled "{workspace_title}" (ids: {ids}). Pass --workspace ID.', err=True
        )
        raise typer.Exit(code=2)
    return matches[0].get("id")


def _surface_http_error(exc: httpx.HTTPStatusError) -> None:
    body = exc.response.text
    try:
        body = json.dumps(exc.response.json(), indent=2)
    except ValueError:
        pass
    typer.echo(f"error: HTTP {exc.response.status_code} from {exc.request.url}\n{body}", err=True)


def _prepare_source(
    file: Path,
    *,
    no_validate: bool,
    scenarios: str | None = None,
) -> tuple[str, str, str, dict[str, Any]]:
    report = _run_validator(file)
    if not no_validate and not report.get("ok"):
        typer.echo(
            typer.style(f"FAIL {file.name} invalid; refusing to sync.", fg=typer.colors.RED, bold=True), err=True
        )
        for entry in report.get("errors") or []:
            typer.echo(f"  error [{entry.get('stage', '?')}]: {entry.get('message', '')}", err=True)
        raise typer.Exit(code=1)

    compiled = report.get("compiled")
    if not compiled:
        typer.echo("error: source did not compile, so the API's required `compiled` field cannot be set.", err=True)
        for entry in report.get("errors") or []:
            typer.echo(f"  error [{entry.get('stage', '?')}]: {entry.get('message', '')}", err=True)
        raise typer.Exit(code=1)

    source = file.read_text(encoding="utf-8").rstrip()
    source_hash = _source_hash(source, scenarios)
    return source, compiled, source_hash, report


def _new_version(
    source: str,
    compiled: str,
    report: dict[str, Any],
    *,
    publish: bool,
    scenarios: str | None = None,
) -> dict[str, Any]:
    metadata = report.get("metadata") or {}
    version: dict[str, Any] = {
        "code": source,
        "compiled": compiled,
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "op": "api_push",
    }
    if scenarios is not None:
        version["scenarios"] = scenarios
    if not publish:
        version["unpublished"] = True
    for report_key, version_key in (
        ("inputSchema", "inputSchema"),
        ("outputSchema", "outputSchema"),
        ("paramsSchema", "paramsSchema"),
    ):
        value = metadata.get(report_key)
        if value not in (None, {}):
            version[version_key] = value
    return version


def _append_version_payload(version: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in version.items() if key not in {"id", "createdAt", "createdBy"}}


def _source_hash(source: str, scenarios: str | None = None) -> str:
    normalized_source = source.rstrip()
    normalized_scenarios = scenarios.rstrip() if scenarios else ""
    if normalized_scenarios:
        return hashlib.sha256(f"{normalized_source}\0{normalized_scenarios}".encode("utf-8")).hexdigest()
    return hashlib.sha256(normalized_source.encode("utf-8")).hexdigest()


def _version_id(version: dict[str, Any], index: int) -> int:
    value = version.get("id")
    if isinstance(value, int) and value >= 0 and not isinstance(value, bool):
        return value
    return index


def _find_version(versions: list[dict[str, Any]], version_id: int | None) -> tuple[int, dict[str, Any]] | None:
    if not versions:
        return None
    if version_id is None:
        index = len(versions) - 1
        return _version_id(versions[index], index), versions[index]
    for index, version in enumerate(versions):
        if _version_id(version, index) == version_id:
            return version_id, version
    return None


def _latest_version_id(versions: list[dict[str, Any]]) -> int | None:
    if not versions:
        return None
    return _version_id(versions[-1], len(versions) - 1)


def _latest_published_version_id_for_source(
    versions: list[dict[str, Any]],
    source_hash: str,
    *,
    include_scenarios: bool = False,
    fallback_scenarios: str | None = None,
) -> int | None:
    last_index = len(versions) - 1
    for index in range(last_index, -1, -1):
        version = versions[index]
        if not _is_record(version) or version.get("unpublished"):
            continue
        code = version.get("code")
        if not isinstance(code, str):
            continue
        version_scenarios: str | None = None
        if include_scenarios:
            raw_scenarios = (
                version.get("scenarios")
                if "scenarios" in version
                else (fallback_scenarios if index == last_index else None)
            )
            version_scenarios = raw_scenarios if isinstance(raw_scenarios, str) else ""
        if _source_hash(code, version_scenarios) == source_hash:
            return _version_id(version, index)
    return None


def _build_history_entry(
    file: Path, source: str, compiled: str, message: str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    now_iso = datetime.now(timezone.utc).isoformat()
    message_id = str(uuid.uuid4())
    content = message or "Synced via label-studio-sdk interface CLI"
    chat_message = {
        "id": message_id,
        "role": "user",
        "content": content,
        "isManualEdit": True,
        "timestamp": now_iso,
    }
    artifact = {
        "code": source,
        "compiled": compiled,
        "createdAt": now_iso,
        "op": "api_push",
        "messageId": message_id,
        "description": message or f"Synced via label-studio-sdk interface CLI ({file.name})",
    }
    return chat_message, artifact


def _interface_schema_payload(report: dict[str, Any]) -> dict[str, Any]:
    metadata = report.get("metadata") or {}
    payload = {}
    if metadata.get("inputSchema") is not None:
        payload["input_schema"] = metadata["inputSchema"]
    if metadata.get("outputSchema") is not None:
        payload["output_schema"] = metadata["outputSchema"]
    extra_metadata = {}
    for key in ("paramsSchema", "regionSchema", "specVersion"):
        if metadata.get(key) not in (None, {}):
            extra_metadata[key] = metadata[key]
    if extra_metadata:
        payload["metadata"] = extra_metadata
    return payload


def _schema_defaults(schema: Any) -> dict[str, Any]:
    if not _is_record(schema) or not _is_record(schema.get("properties")):
        return {}
    defaults: dict[str, Any] = {}
    for key, value in schema["properties"].items():
        if _is_record(value) and "default" in value:
            defaults[key] = value["default"]
    return defaults


def _write_bundle_file(path: Path, contents: str, *, force: bool) -> None:
    if path.exists() and not force:
        typer.echo(f"error: refusing to overwrite {path}. Use --force to overwrite.", err=True)
        raise typer.Exit(code=2)
    path.write_text(contents, encoding="utf-8")
    typer.echo(f"wrote {path}")


def _json_file_contents(value: Any) -> str:
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def _sync_interface(
    *,
    ctx: typer.Context | None,
    file: Path,
    interface_id: int | None,
    title: str | None,
    workspace_id: int | None,
    workspace_title: str | None,
    token: str | None,
    lse_url: str | None,
    no_validate: bool,
    force: bool,
    dry_run: bool,
    message: str | None,
    publish: bool,
) -> SyncResult | None:
    resolved_token = _resolve_token(ctx, token)
    if not resolved_token:
        typer.echo("error: --token or LABEL_STUDIO_API_KEY is required", err=True)
        raise typer.Exit(code=2)

    file = file.resolve()
    base = _resolve_base_url(ctx, lse_url)
    scenario_file = _resolve_bundle_file(file.parent, None, SCENARIO_FILE_CANDIDATES)
    scenarios = _load_scenarios(scenario_file)
    source, compiled, source_hash, report = _prepare_source(file, no_validate=no_validate, scenarios=scenarios)
    sidecar = _read_sidecar(file)
    sidecar_entry = sidecar.get(base) if isinstance(sidecar, dict) else None

    if interface_id is not None:
        target_id = interface_id
    elif sidecar_entry and sidecar_entry.get("interface_id"):
        target_id = int(sidecar_entry["interface_id"])
    else:
        target_id = None

    chosen_title = title or (sidecar_entry or {}).get("title") or _default_title(file)
    task_file = _resolve_bundle_file(file.parent, None, TASK_FILE_CANDIDATES)
    task_data = _load_task(task_file, base, embed_local_files=False)
    task_hash = _task_hash(task_data)
    action = "create" if target_id is None else "update"
    if (
        not publish
        and not force
        and target_id is not None
        and sidecar_entry
        and sidecar_entry.get("last_pushed_hash") == source_hash
        # FIT-3894: an edit to task.json alone must still reach the interface's sample data.
        and (task_hash is None or sidecar_entry.get("last_pushed_task_hash") == task_hash)
    ):
        action = "skip"

    if dry_run:
        typer.echo(
            json.dumps(
                {
                    "action": action,
                    "base_url": base,
                    "file": str(file),
                    "interface_id": target_id,
                    "title": chosen_title,
                    "workspace": workspace_id,
                    "workspace_title": workspace_title,
                    "source_hash": source_hash,
                    "publish": publish,
                },
                indent=2,
            )
        )
        return None

    if action == "skip" and target_id is not None:
        typer.echo(f"no changes (hash {source_hash[:8]}), skipping. Use --force to sync anyway.")
        return SyncResult(
            interface_id=target_id,
            title=chosen_title,
            status="skipped",
            base_url=base,
            source_hash=source_hash,
            source_version=(sidecar_entry or {}).get("source_version"),
            workspace_id=(sidecar_entry or {}).get("workspace"),
        )

    headers = _auth_headers(resolved_token, base_url=base)
    new_version = _new_version(source, compiled, report, publish=publish, scenarios=scenarios)
    history_message, artifact = _build_history_entry(file, source, compiled, message)
    schema_payload = _interface_schema_payload(report)
    sample_only = False

    with httpx.Client(headers=headers, timeout=30.0) as client:
        try:
            if target_id is not None:
                existing_resp = client.get(f"{base}/api/interfaces/{target_id}/")
                existing_resp.raise_for_status()
                existing = existing_resp.json()
                prev_versions = existing.get("versions") or []
                if not force:
                    existing_scenarios = (
                        existing.get("scenarios")
                        if scenarios is not None and isinstance(existing.get("scenarios"), str)
                        else ("" if scenarios is not None else None)
                    )
                    existing_hash = _source_hash(existing.get("code") or "", existing_scenarios)
                    published_source_version = (
                        (
                            0
                            if not prev_versions and (existing.get("code") or "").strip()
                            else _latest_published_version_id_for_source(
                                prev_versions,
                                source_hash,
                                include_scenarios=scenarios is not None,
                                fallback_scenarios=existing_scenarios,
                            )
                        )
                        if publish and existing_hash == source_hash
                        else None
                    )
                    if (
                        existing_hash == source_hash
                        and task_data is not None
                        and task_data != existing.get("data_sample")
                        and (not publish or published_source_version is not None)
                    ):
                        resp = client.patch(f"{base}/api/interfaces/{target_id}/", json={"data_sample": task_data})
                        resp.raise_for_status()
                        data = resp.json()
                        sample_only = True
                        status = "updated"
                        source_version = (
                            published_source_version if publish else (sidecar_entry or {}).get("source_version")
                        )
                        if source_version is None:
                            source_version = _latest_version_id(prev_versions)
                        typer.echo(
                            typer.style(
                                f"updated sample data of interface #{target_id} from {task_file.name} (code unchanged)",
                                fg=typer.colors.GREEN,
                            )
                        )
                    elif existing_hash == source_hash:
                        if publish:
                            if published_source_version is not None:
                                typer.echo(
                                    f"no changes vs published interface #{target_id}, skipping. "
                                    "Use --force to sync anyway."
                                )
                                return SyncResult(
                                    interface_id=target_id,
                                    title=existing.get("title") or chosen_title,
                                    status="skipped",
                                    base_url=base,
                                    source_hash=source_hash,
                                    source_version=published_source_version,
                                    workspace_id=existing.get("workspace"),
                                )
                        else:
                            typer.echo(f"no changes vs interface #{target_id}, skipping. Use --force to sync anyway.")
                            return SyncResult(
                                interface_id=target_id,
                                title=existing.get("title") or chosen_title,
                                status="skipped",
                                base_url=base,
                                source_hash=source_hash,
                                source_version=(sidecar_entry or {}).get("source_version"),
                                workspace_id=existing.get("workspace"),
                            )

            if target_id is not None and not sample_only:
                payload: dict[str, Any] = {
                    "code": source,
                    "compiled": compiled,
                    "versions": [_append_version_payload(new_version)],
                    "messages": [*(existing.get("messages") or []), history_message],
                    "artifacts": [*(existing.get("artifacts") or []), artifact],
                }
                if scenarios is not None:
                    payload["scenarios"] = scenarios
                if task_data is not None:
                    payload["data_sample"] = task_data
                if title:
                    payload["title"] = title
                payload.update({key: value for key, value in schema_payload.items() if key != "metadata"})
                existing_metadata = existing.get("metadata") if _is_record(existing.get("metadata")) else {}
                merged_metadata = {**existing_metadata, **(schema_payload.get("metadata") or {})}
                metadata_changed = bool(schema_payload.get("metadata"))
                if (
                    _code_uses_interface_components(source)
                    and merged_metadata.get("useInterfaceComponents") is not True
                ):
                    merged_metadata["useInterfaceComponents"] = True
                    metadata_changed = True
                if metadata_changed:
                    payload["metadata"] = merged_metadata
                resp = client.post(f"{base}/api/interfaces/{target_id}/append_versions/", json=payload)
                resp.raise_for_status()
                data = resp.json()
                source_version = _latest_version_id(data.get("versions") or prev_versions)
                status = "updated"
                typer.echo(
                    typer.style(f"updated interface #{data['id']} ({data.get('title', '')})", fg=typer.colors.GREEN)
                )
            elif target_id is None:
                resolved_workspace_id = _resolve_workspace(client, base, workspace_id, workspace_title)
                create_metadata = {
                    **(schema_payload.get("metadata") or {}),
                    "useInterfaceComponents": _code_uses_interface_components(source),
                }
                payload = {
                    "title": chosen_title,
                    "code": source,
                    "compiled": compiled,
                    "versions": [new_version],
                    "messages": [history_message],
                    "artifacts": [artifact],
                    **{key: value for key, value in schema_payload.items() if key != "metadata"},
                    "metadata": create_metadata,
                }
                if scenarios is not None:
                    payload["scenarios"] = scenarios
                if task_data is not None:
                    payload["data_sample"] = task_data
                if resolved_workspace_id is not None:
                    payload["workspace"] = resolved_workspace_id
                resp = client.post(f"{base}/api/interfaces/", json=payload)
                resp.raise_for_status()
                data = resp.json()
                target_id = int(data["id"])
                source_version = 0
                status = "created"
                typer.echo(typer.style(f"created interface #{target_id} ({chosen_title!r})", fg=typer.colors.GREEN))
        except httpx.HTTPStatusError as exc:
            _surface_http_error(exc)
            raise typer.Exit(code=1) from None

    if sample_only:
        existing_sidecar_pref = (sidecar_entry or {}).get("use_interface_components")
        synced_use_components = (
            existing_sidecar_pref
            if isinstance(existing_sidecar_pref, bool)
            else _saved_component_setting(existing.get("metadata"), None, source)
        )
    else:
        synced_metadata = data.get("metadata") if _is_record(data.get("metadata")) else payload.get("metadata")
        synced_use_components = _saved_component_setting(synced_metadata, None, source)

    sidecar = sidecar if isinstance(sidecar, dict) else {}
    sidecar[base] = {
        "interface_id": target_id,
        "title": data.get("title") or chosen_title,
        "workspace": data.get("workspace"),
        "source_version": source_version,
        "use_interface_components": synced_use_components,
        "last_pushed_hash": source_hash,
        "last_pushed_task_hash": task_hash,
        "last_pushed_at": datetime.now(timezone.utc).isoformat(),
    }
    sidecar_path = _write_sidecar(file, sidecar)
    typer.echo(f"wrote {sidecar_path.name}")

    return SyncResult(
        interface_id=target_id,
        title=data.get("title") or chosen_title,
        status=status,
        base_url=base,
        source_hash=source_hash,
        source_version=source_version,
        workspace_id=data.get("workspace"),
    )


@app.command()
def preview(
    ctx: typer.Context,
    file: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=True,
        dir_okay=True,
        readable=True,
        help="Path to the .jsx module or interface directory.",
    ),
    task: Path | None = typer.Option(
        None, "--task", exists=True, dir_okay=False, readable=True, help="Task data JSON."
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        envvar="LABEL_STUDIO_API_KEY",
        help="Label Studio API token.",
    ),
    lse_url: str | None = typer.Option(
        None,
        "--lse-url",
        "--base-url",
        envvar="LABEL_STUDIO_URL",
        help="Base URL of the Label Studio instance.",
    ),
    no_open: bool = typer.Option(False, "--no-open", help="Do not open the browser."),
    offline: bool = typer.Option(False, "--offline", help="Use only a previously verified preview asset cache."),
) -> None:
    """Run a capability-protected local playground and live-sync local changes."""
    try:
        from watchfiles import watch
    except ImportError:
        typer.echo("error: `watchfiles` is required for preview. Reinstall label-studio-sdk dependencies.", err=True)
        raise typer.Exit(code=2) from None

    source_path = file
    task = _resolve_bundle_file(source_path, task, TASK_FILE_CANDIDATES)
    base = _resolve_base_url(ctx, lse_url)
    task_data = _load_task(task, base)
    file = _resolve_interface_file(source_path).resolve()
    task = task.resolve() if task is not None else None
    interface_id = _sidecar_interface_id_for_origin(file, base)
    workspace_id = _sidecar_workspace_for_origin(file, base)
    cache = PreviewAssetCache(base)
    # `--offline` skips asset network only; keep a resolved token so Save BFF still works.
    resolved_token = _resolve_token(ctx, token)
    auth_provider: AuthHeaderProvider | None = None
    headers: dict[str, str] = {}
    if resolved_token:
        try:
            auth_provider = _auth_header_provider(resolved_token, base)
            headers = auth_provider()
        except _AUTH_ERRORS as exc:
            _report_auth_error(exc)
            if cache.current_snapshot() is None:
                raise typer.Exit(code=1) from None
            auth_provider = None
            headers = {}
            typer.echo("warning: token refresh failed; using verified preview cache", err=True)
    try:
        with httpx.Client(timeout=30.0, follow_redirects=False) as client:
            snapshot = cache.resolve(client=client, headers=headers, offline=offline)
    except ProtocolMismatchError as exc:
        typer.echo(f"error: preview protocol mismatch: {exc}", err=True)
        raise typer.Exit(code=1) from None
    except (PreviewCacheError, InvalidPreviewManifestError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    if snapshot.warning:
        typer.echo(f"warning: {snapshot.warning}", err=True)

    cache.acquire_lease(snapshot.root)
    try:
        with LocalPreviewServer(
            asset_root=snapshot.root,
            upstream_origin=base,
            auth_header_provider=auth_provider,
            bound_interface_id=interface_id,
            on_interface_bound=lambda payload: _persist_preview_binding(file, base, payload),
            fetch_components=not offline,
        ) as server:
            playground_url = server.url
            typer.echo(f"playground: {playground_url}")
            typer.echo(f"assets:     {snapshot.source} (protocol {snapshot.protocol_version})")
            typer.echo(f"watching:   {file}")
            if task_data is not None:
                typer.echo(f"task data:  {task}")

            code = file.read_text(encoding="utf-8")
            last_pushed_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
            server.publish_file_update(
                code=code,
                task=task_data,
                interface_id=interface_id,
                lse_url=base,
                workspace=workspace_id,
            )
            if not no_open:
                webbrowser.open(playground_url)

            try:
                current_task_data = task_data
                task_media_refs = _task_local_file_refs(task)
                watch_dir = file.parent
                for changes in watch(watch_dir, step=200, recursive=False):
                    changed_paths = {Path(path).resolve() for _, path in changes}
                    file_changed = file in changed_paths
                    task_changed = False
                    if task is None:
                        resolved_task = _resolve_bundle_file(source_path, None, TASK_FILE_CANDIDATES)
                        if resolved_task is not None:
                            task = resolved_task.resolve()
                            task_changed = True
                    else:
                        # Media copied in after task.json (or replaced) must re-embed, not wait for a task save.
                        task_changed = task in changed_paths or not changed_paths.isdisjoint(task_media_refs)

                    if not file_changed and not task_changed:
                        continue
                    try:
                        code = file.read_text(encoding="utf-8")
                    except OSError as exc:
                        typer.echo(f"  read failed: {exc}", err=True)
                        continue
                    source_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
                    if source_hash == last_pushed_hash and not task_changed:
                        continue
                    if task_changed and task is not None:
                        current_task_data = _load_task(task, base)
                        task_media_refs = _task_local_file_refs(task)
                    # Sidecar may be written by sync/Save after preview started; refresh each publish.
                    interface_id = _sidecar_interface_id_for_origin(file, base)
                    workspace_id = _sidecar_workspace_for_origin(file, base)
                    server.publish_file_update(
                        code=code,
                        task=current_task_data,
                        interface_id=interface_id,
                        lse_url=base,
                        workspace=workspace_id,
                    )
                    last_pushed_hash = source_hash
                    suffix = " and task data" if task_changed else ""
                    typer.echo(f"  updated {len(code)} bytes{suffix}")
            except KeyboardInterrupt:
                typer.echo("\nbye")
    finally:
        cache.release_lease(snapshot.root)


@app.command()
def validate(
    ctx: typer.Context,
    file: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=True,
        dir_okay=True,
        readable=True,
        help="Path to the .jsx module or interface directory.",
    ),
    scenario: Path | None = typer.Option(
        None,
        "--scenario",
        exists=True,
        dir_okay=False,
        readable=True,
        help="Interaction scenario JS module.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the raw JSON report."),
    quality: bool = typer.Option(
        False,
        "--quality",
        help="Also run the Screen design-system and contract check: contract errors fail, style warnings do not.",
    ),
    token: str | None = typer.Option(None, "--token", envvar="LABEL_STUDIO_API_KEY", help="Label Studio API token."),
    lse_url: str | None = typer.Option(
        None,
        "--lse-url",
        "--base-url",
        help="Label Studio URL used to fetch editor-standalone assets when scenarios use InterfaceComponents (defaults to LABEL_STUDIO_URL).",
    ),
) -> None:
    """Validate an interface offline (and optionally execute Playwright scenarios)."""
    source_path = file
    scenario = _resolve_bundle_file(source_path, scenario, SCENARIO_FILE_CANDIDATES)
    file = _resolve_interface_file(source_path)
    report = _run_validator(file, quality=quality)
    scenario_report = None
    if scenario is not None:
        if report.get("staticOk", report.get("ok")):
            scenario_report = _run_scenarios(file, scenario, ctx=ctx, lse_url=lse_url, token=token)
        else:
            scenario_report = {
                "ok": False,
                "skipped": True,
                "scenarioFile": str(scenario.resolve()),
                "errors": [{"stage": "scenario", "message": "Skipped because static validation failed."}],
                "scenarios": [],
            }
        report["scenario"] = scenario_report

    overall_ok = bool(report.get("ok")) and (scenario_report is None or bool(scenario_report.get("ok")))
    if as_json:
        typer.echo(json.dumps(report, indent=2))
    else:
        _print_static_report(file, report, overall_ok=overall_ok)
        if scenario_report is not None:
            _print_scenario_report(scenario_report)
    raise typer.Exit(code=0 if overall_ok else 1)


@app.command()
def sync(
    ctx: typer.Context,
    file: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=True,
        dir_okay=True,
        readable=True,
        help="Path to the .jsx module or interface directory.",
    ),
    interface_id: int | None = typer.Option(None, "--id", help="Existing interface id. Defaults to sidecar lookup."),
    title: str | None = typer.Option(None, "--title", help="Interface title. Defaults to the filename."),
    workspace_id: int | None = typer.Option(None, "--workspace", help="Workspace id for a newly created interface."),
    workspace_title: str | None = typer.Option(
        None, "--workspace-title", help="Workspace title for a newly created interface."
    ),
    token: str | None = typer.Option(None, "--token", envvar="LABEL_STUDIO_API_KEY", help="Label Studio API token."),
    lse_url: str | None = typer.Option(
        None,
        "--lse-url",
        "--base-url",
        envvar="LABEL_STUDIO_URL",
        help="Base URL of the Label Studio instance.",
    ),
    no_validate: bool = typer.Option(
        False, "--no-validate", help="Skip validation gate; compilation is still required."
    ),
    force: bool = typer.Option(False, "--force", help="Sync even when the source hash is unchanged."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would happen without writing to the server."),
    message: str | None = typer.Option(None, "--message", help="History message for this synced version."),
    publish: bool = typer.Option(False, "--publish", help="Create a published version instead of a local draft."),
) -> None:
    """Create or update a saved interface from a local file."""
    file = _resolve_interface_file(file)
    _sync_interface(
        ctx=ctx,
        file=file,
        interface_id=interface_id,
        title=title,
        workspace_id=workspace_id,
        workspace_title=workspace_title,
        token=token,
        lse_url=lse_url,
        no_validate=no_validate,
        force=force,
        dry_run=dry_run,
        message=message,
        publish=publish,
    )


@app.command()
def pull(
    ctx: typer.Context,
    directory: Path = typer.Argument(Path("."), file_okay=False, help="Directory to write the interface bundle into."),
    interface_id: int = typer.Option(..., "--id", help="Saved interface id."),
    version_id: int | None = typer.Option(
        None, "--version", min=0, help="Stable version id to pull. Defaults to the latest version."
    ),
    token: str | None = typer.Option(None, "--token", envvar="LABEL_STUDIO_API_KEY", help="Label Studio API token."),
    lse_url: str | None = typer.Option(
        None,
        "--lse-url",
        "--base-url",
        envvar="LABEL_STUDIO_URL",
        help="Base URL of the Label Studio instance.",
    ),
    force: bool = typer.Option(False, "--force", help="Overwrite existing local bundle files."),
) -> None:
    """Pull a saved interface into a local bundle.

    Records ``use_interface_components`` in the sidecar so pre-components interfaces stay opted out locally
    until explicitly overridden via ``INTERFACE_SKILL_INTERFACES_COMPONENTS=true`` (in shell or ``.env``)
    or ``resolve-flags.mjs --interfaces-components``.
    """
    resolved_token = _resolve_token(ctx, token)
    if not resolved_token:
        typer.echo("error: --token or LABEL_STUDIO_API_KEY is required", err=True)
        raise typer.Exit(code=2)

    base = _resolve_base_url(ctx, lse_url)
    headers = _auth_headers(resolved_token, base_url=base)
    with httpx.Client(headers=headers, timeout=30.0) as client:
        try:
            resp = client.get(f"{base}/api/interfaces/{interface_id}/")
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPStatusError as exc:
            _surface_http_error(exc)
            raise typer.Exit(code=1) from None

    if not _is_record(data):
        typer.echo("error: interface API response was not a JSON object", err=True)
        raise typer.Exit(code=1)

    versions = [version for version in data.get("versions") or [] if _is_record(version)]
    selected = _find_version(versions, version_id)
    if selected is None and version_id is not None:
        typer.echo(f"error: interface #{interface_id} has no version {version_id}", err=True)
        raise typer.Exit(code=2)

    source_version: int | None
    selected_version: dict[str, Any] | None
    if selected is None:
        source_version = None
        selected_version = None
    else:
        source_version, selected_version = selected

    source = selected_version.get("code") if selected_version is not None else None
    if not isinstance(source, str) or not source:
        source = data.get("code")
    if not isinstance(source, str) or not source:
        typer.echo("error: interface response did not include source code", err=True)
        raise typer.Exit(code=1)

    params_schema = selected_version.get("paramsSchema") if selected_version is not None else None
    if not _is_record(params_schema):
        metadata = data.get("metadata")
        params_schema = metadata.get("paramsSchema") if _is_record(metadata) else None
    params_defaults = _schema_defaults(params_schema)

    task_data = data.get("data_sample")
    if not _is_record(task_data):
        task_data = {}

    scenarios: str | None = None
    if selected_version is not None and isinstance(selected_version.get("scenarios"), str):
        scenarios = selected_version["scenarios"]
    elif isinstance(data.get("scenarios"), str):
        scenarios = data["scenarios"]
    has_scenarios = bool(scenarios and scenarios.strip())

    directory = directory.resolve()
    screen_path = directory / "Screen.jsx"
    task_path = directory / "task.json"
    params_path = directory / "params.json"
    scenarios_path = directory / "scenarios.js"
    planned_files = [screen_path, task_path, _sidecar_path(screen_path)]
    if params_defaults:
        planned_files.append(params_path)
    if has_scenarios:
        planned_files.append(scenarios_path)

    existing = [path for path in planned_files if path.exists()]
    if existing and not force:
        names = ", ".join(path.name for path in existing)
        typer.echo(f"error: refusing to overwrite existing files: {names}. Use --force to overwrite.", err=True)
        raise typer.Exit(code=2)

    directory.mkdir(parents=True, exist_ok=True)
    source_to_write = source.rstrip() + "\n"
    _write_bundle_file(screen_path, source_to_write, force=force)
    _write_bundle_file(task_path, _json_file_contents(task_data), force=force)
    if params_defaults:
        _write_bundle_file(params_path, _json_file_contents(params_defaults), force=force)
    if has_scenarios and scenarios is not None:
        _write_bundle_file(scenarios_path, scenarios.rstrip() + "\n", force=force)

    version_usage = selected_version.get("componentUsage") if selected_version is not None else None
    use_interface_components = _saved_component_setting(data.get("metadata"), version_usage, source)
    source_hash = _source_hash(source, scenarios if has_scenarios else None)
    sidecar = {
        base: {
            "interface_id": interface_id,
            "title": data.get("title"),
            "workspace": data.get("workspace"),
            "source_version": source_version,
            "use_interface_components": use_interface_components,
            "last_pushed_hash": source_hash,
            "last_pushed_at": datetime.now(timezone.utc).isoformat(),
        }
    }
    sidecar_path = _write_sidecar(screen_path, sidecar)
    typer.echo(f"wrote {sidecar_path}")
    typer.echo(typer.style(f"pulled interface #{interface_id} ({data.get('title', '')})", fg=typer.colors.GREEN))
    if not use_interface_components:
        typer.echo(
            typer.style(
                f"note: interface #{interface_id} does not use Interface Components; "
                "local authoring keeps them off by default (set INTERFACE_SKILL_INTERFACES_COMPONENTS=true "
                "or pass --interfaces-components to resolve-flags.mjs to opt in).",
                fg=typer.colors.YELLOW,
            )
        )


def _create_project(
    *,
    api_key: str,
    base_url: str,
    title: str,
    description: str,
    workspace_id: int | None,
    interface_id: int,
    source_version: int | None,
    params: Any,
) -> Any:
    from label_studio_sdk import LabelStudio
    from label_studio_sdk.projects.client import OMIT

    client = LabelStudio(api_key=api_key, base_url=base_url)
    return client.projects.create(
        title=title,
        description=description,
        workspace=OMIT if workspace_id is None else workspace_id,
        is_draft=False,
        label_config="<View></View>",
        use_custom_interface=True,
        source_interface_id=interface_id,
        source_interface_version=source_version,
        custom_interface_params=params,
    )


def _project_id(project: Any) -> int | None:
    if isinstance(project, dict):
        return project.get("id")
    return getattr(project, "id", None)


@app.command()
def start(
    ctx: typer.Context,
    file: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=True,
        dir_okay=True,
        readable=True,
        help="Path to the .jsx module or interface directory.",
    ),
    project_title: str | None = typer.Option(
        None, "--project-title", help="Project title. Defaults to interface title."
    ),
    description: str = typer.Option("", "--description", help="Project description."),
    params: Path | None = typer.Option(
        None,
        "--params",
        exists=True,
        dir_okay=False,
        readable=True,
        help="JSON file with custom interface params for the project.",
    ),
    interface_id: int | None = typer.Option(None, "--id", help="Existing interface id. Defaults to sidecar lookup."),
    interface_title: str | None = typer.Option(None, "--title", help="Interface title when creating a new interface."),
    workspace_id: int | None = typer.Option(None, "--workspace", help="Workspace id for the interface/project."),
    workspace_title: str | None = typer.Option(None, "--workspace-title", help="Workspace title for the interface."),
    token: str | None = typer.Option(None, "--token", envvar="LABEL_STUDIO_API_KEY", help="Label Studio API token."),
    lse_url: str | None = typer.Option(
        None,
        "--lse-url",
        "--base-url",
        envvar="LABEL_STUDIO_URL",
        help="Base URL of the Label Studio instance.",
    ),
    no_validate: bool = typer.Option(
        False, "--no-validate", help="Skip validation gate; compilation is still required."
    ),
    force: bool = typer.Option(False, "--force", help="Sync even when the source hash is unchanged."),
    no_open: bool = typer.Option(False, "--no-open", help="Do not open the created project."),
) -> None:
    """Sync an interface, then create a project from it."""
    resolved_token = _resolve_token(ctx, token)
    if not resolved_token:
        typer.echo("error: --token or LABEL_STUDIO_API_KEY is required", err=True)
        raise typer.Exit(code=2)

    source_path = file
    params = _resolve_bundle_file(source_path, params, PARAMS_FILE_CANDIDATES)
    file = _resolve_interface_file(source_path)
    sync_result = _sync_interface(
        ctx=ctx,
        file=file,
        interface_id=interface_id,
        title=interface_title,
        workspace_id=workspace_id,
        workspace_title=workspace_title,
        token=resolved_token,
        lse_url=lse_url,
        no_validate=no_validate,
        force=force,
        dry_run=False,
        message=None,
        publish=True,
    )
    if sync_result is None:
        raise typer.Exit(code=2)

    project_params = _load_json_file(params, label="params file") if params else None
    base = _resolve_base_url(ctx, lse_url)
    title = project_title or f"{sync_result.title} Project"
    project = _create_project(
        api_key=resolved_token,
        base_url=base,
        title=title,
        description=description,
        workspace_id=workspace_id if workspace_id is not None else sync_result.workspace_id,
        interface_id=sync_result.interface_id,
        source_version=sync_result.source_version,
        params=project_params,
    )
    project_id = _project_id(project)
    if project_id is None:
        typer.echo("created project, but the SDK response did not include an id", err=True)
        return
    project_url = f"{base}/projects/{project_id}/data"
    typer.echo(typer.style(f"created project #{project_id} ({title!r})", fg=typer.colors.GREEN))
    typer.echo(f"project: {project_url}")
    if not no_open:
        webbrowser.open(project_url)


SCREEN_TEMPLATE = """const labels = ["Positive", "Negative"];
const REGION_ID = "sentiment-choice";

function Screen({ task, regions, params, readOnly, addRegion, updateRegion }) {
  const text = getField(task.data, params?.textField ?? "text") ?? "Add text in task.json";
  const current = (regions || []).find((r) => r.id === REGION_ID);
  const selected = current?.labels?.[0];

  // Every change goes through addRegion/updateRegion so the shell records undo/redo history.
  const choose = (label) => {
    if (readOnly) return;
    if (current) updateRegion(REGION_ID, { labels: [label] });
    else addRegion({ id: REGION_ID, type: "choices", labels: [label] });
  };

  return (
    <div className="p-6 bg-neutral-background text-neutral-content">
      <p>{String(text)}</p>
      <div style={{ display: "flex", gap: 8 }}>
        {labels.map((label) => (
          <button
            key={label}
            type="button"
            aria-pressed={selected === label}
            className={selected === label ? "bg-primary-surface border-primary-border" : "bg-neutral-surface border-neutral-border"}
            style={{ borderWidth: 1, borderRadius: 6, padding: "6px 12px" }}
            onClick={() => choose(label)}
          >
            {label}
          </button>
        ))}
      </div>
    </div>
  );
}

function getResults(regions) {
  return (regions || [])
    .filter((r) => r.type === "choices" && r.labels?.length)
    .map((r) => ({
      id: r.id,
      from_name: "sentiment",
      to_name: "text",
      type: "choices",
      value: { choices: r.labels },
      origin: "manual",
    }));
}

function parseResults(results) {
  const regions = (results || [])
    .filter((r) => r.type === "choices" && r.from_name === "sentiment")
    .map((r) => ({ id: REGION_ID, type: "choices", labels: r.value?.choices || [] }));
  return { regions, relations: [] };
}

({
  default: Screen,
  getResults,
  parseResults,
  paramsSchema: {
    type: "object",
    properties: {
      textField: { type: "string", title: "Text field", default: "text" },
    },
  },
  inputSchema: {
    type: "object",
    properties: {
      text: { type: "dataField", dataType: "string", default: "text" },
    },
  },
  outputSchema: {
    type: "object",
    properties: {
      sentiment: { type: "string", enum: labels },
    },
  },
})
"""

SCREEN_COMPONENTS_TEMPLATE = """const labels = ["Positive", "Negative"];
const REGION_ID = "sentiment-choice";

function Screen({ task, regions, params, readOnly, hotkeys, addRegion, updateRegion }) {
  // Read Interface Components by property; never destructure window.InterfaceComponents.
  const ChoiceGroup = window.InterfaceComponents.ChoiceGroup;
  const text = getField(task.data, params?.textField ?? "text") ?? "Add text in task.json";
  const current = (regions || []).find((r) => r.id === REGION_ID);

  // Every change goes through addRegion/updateRegion so the shell records undo/redo history.
  const choose = (next) => {
    if (readOnly) return;
    const patch = { labels: next, _value: { choices: next } };
    if (current) updateRegion(REGION_ID, patch);
    else addRegion({ id: REGION_ID, type: "choices", _fromName: "sentiment", _toName: "text", ...patch });
  };

  return (
    <div className="p-6 bg-neutral-background text-neutral-content">
      <p>{String(text)}</p>
      <ChoiceGroup
        choices={labels.map((value) => ({ value }))}
        value={current?.labels || []}
        onChange={choose}
        choice="single-radio"
        layout="radio"
        ariaLabel="Sentiment"
        readOnly={readOnly}
        hotkeys={hotkeys}
      />
    </div>
  );
}

function getResults(regions) {
  return (regions || [])
    .filter((r) => r.type === "choices" && r.labels?.length)
    .map((r) => ({
      id: r.id,
      from_name: "sentiment",
      to_name: "text",
      type: "choices",
      value: { choices: r.labels },
      origin: "manual",
    }));
}

function parseResults(results) {
  const regions = (results || [])
    .filter((r) => r.type === "choices" && r.from_name === "sentiment")
    .map((r) => ({ id: REGION_ID, type: "choices", labels: r.value?.choices || [] }));
  return { regions, relations: [] };
}

({
  default: Screen,
  getResults,
  parseResults,
  paramsSchema: {
    type: "object",
    properties: {
      textField: { type: "string", title: "Text field", default: "text" },
    },
  },
  inputSchema: {
    type: "object",
    properties: {
      text: { type: "dataField", dataType: "string", default: "text" },
    },
  },
  outputSchema: {
    type: "object",
    properties: {
      sentiment: { type: "string", enum: labels },
    },
  },
})
"""

TASK_TEMPLATE = """{
  "text": "The interface CLI is ready to use."
}
"""

SCENARIO_TEMPLATE = """export default [
  {
    name: "selects a label",
    task: {
      data: {
        text: "The interface CLI is ready to use."
      }
    },
    // Declaration order is execution order. Each step must run exactly once and
    // unconditionally, so the whole plan is known before the scenario runs.
    steps: {
      pick: (label) => `select the ${label} sentiment`
    },
    async run({ page, step }) {
      step.pick("Positive");
      await page.getByRole("button", { name: "Positive" }).click();
    },
    expect: {
      visibleText: ["The interface CLI is ready to use."],
      results: [
        {
          from_name: "sentiment",
          type: "choices",
          value: { choices: ["Positive"] }
        }
      ]
    }
  }
];
"""

SCENARIO_COMPONENTS_TEMPLATE = SCENARIO_TEMPLATE.replace(
    'await page.getByRole("button", { name: "Positive" }).click();',
    'await page.getByRole("radio", { name: "Positive" }).click();',
)

AUTHORING_CAPABILITIES_PATH = "/api/interfaces/authoring-capabilities/"

_JS_TOKEN_RE = re.compile(
    r'"(?:\\.|[^"\\\n])*"'
    r"|'(?:\\.|[^'\\\n])*'"
    r"|`(?:\\.|[^`\\])*`"
    r"|/\*[\s\S]*?\*/"
    r"|//[^\n]*"
)
_REQUIRED_COMPONENTS_RE = re.compile(r"\brequiredComponents\s*:\s*\[([^\]]*)\]")
_QUOTED_NAME_RE = re.compile(r"""['"]([A-Za-z_$][A-Za-z0-9_$]*)['"]""")


def _strip_js_comments(source: str) -> str:
    return _JS_TOKEN_RE.sub(lambda m: "" if m.group(0).startswith(("//", "/*")) else m.group(0), source)


def _code_uses_interface_components(source: str | None) -> bool:
    """Return True when Screen code references InterfaceComponents (ignoring comments)."""
    if not isinstance(source, str) or not source.strip():
        return False
    stripped = _strip_js_comments(source)
    if "@humansignal/interface-components" in stripped or re.search(r"\bInterfaceComponents\b", stripped):
        return True
    return any(_QUOTED_NAME_RE.search(match.group(1)) is not None for match in _REQUIRED_COMPONENTS_RE.finditer(stripped))


def _saved_component_setting(metadata: Any, version_usage: Any, code: str | None) -> bool:
    """Resolve whether an existing saved interface opts into Interface Components (FIT-3921)."""
    if _is_record(metadata) and isinstance(metadata.get("useInterfaceComponents"), bool):
        return metadata["useInterfaceComponents"]
    usage = (
        version_usage
        if _is_record(version_usage)
        else (metadata.get("component_usage") if _is_record(metadata) else None)
    )
    if _is_record(usage) and "interface_components" in usage:
        components = usage.get("interface_components")
        return isinstance(components, list) and len(components) > 0
    return _code_uses_interface_components(code)


def _parse_bool_env(name: str) -> bool | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return None


def _env_interfaces_components_override() -> bool | None:
    explicit = _parse_bool_env("INTERFACE_SKILL_INTERFACES_COMPONENTS")
    if explicit is not None:
        return explicit
    preset = (os.getenv("INTERFACE_SKILL_CAPABILITIES_PRESET") or "").strip().lower()
    if preset in {"ic", "all"}:
        return True
    if preset == "off":
        return False
    if _parse_bool_env("INTERFACE_SKILL_FLAGS_ON") is True:
        return True
    if _parse_bool_env("INTERFACE_SKILL_FLAGS_OFF") is True:
        return False
    return None


def _host_interfaces_components_enabled(
    ctx: typer.Context | None,
    *,
    lse_url: str | None = None,
    token: str | None = None,
) -> bool:
    """Return True when explicitly enabled by env override or when the target host reports ``interfaces_components``."""
    env_override = _env_interfaces_components_override()
    if env_override is not None:
        return env_override
    base = _explicit_base_url(ctx, lse_url)
    resolved_token = _resolve_token(ctx, token)
    if not base or not resolved_token:
        return False
    try:
        headers = _auth_header_provider(resolved_token, base)()
        with httpx.Client(headers=headers, timeout=5.0, follow_redirects=False) as client:
            resp = client.get(f"{base}{AUTHORING_CAPABILITIES_PATH}")
        if resp.status_code != 200:
            return False
        payload = resp.json()
    except (*_AUTH_ERRORS, OSError):
        return False
    capabilities = payload.get("capabilities") if _is_record(payload) else None
    if not _is_record(capabilities):
        return False
    return bool(
        capabilities.get("interfaces_components") is True or capabilities.get("interfacesComponentsEnabled") is True
    )


@app.command()
def init(
    ctx: typer.Context,
    directory: Path = typer.Argument(Path("."), file_okay=False, help="Directory to scaffold into."),
    force: bool = typer.Option(False, "--force", help="Overwrite existing scaffold files."),
    token: str | None = typer.Option(None, "--token", envvar="LABEL_STUDIO_API_KEY", help="Label Studio API token."),
    lse_url: str | None = typer.Option(
        None,
        "--lse-url",
        "--base-url",
        help="Base URL of the Label Studio instance (defaults to LABEL_STUDIO_URL).",
    ),
) -> None:
    """Create starter interface files.

    Set ``INTERFACE_SKILL_INTERFACES_COMPONENTS=true|false`` to override whether starter files use Interface Components.
    """
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    target_paths = (
        directory / "Screen.jsx",
        directory / "task.json",
        directory / "scenarios.js",
    )
    existing = [path for path in target_paths if path.exists()]
    if existing and not force:
        names = ", ".join(path.name for path in existing)
        typer.echo(f"error: refusing to overwrite existing files: {names}. Use --force to overwrite.", err=True)
        raise typer.Exit(code=2)

    use_components = _host_interfaces_components_enabled(ctx, lse_url=lse_url, token=token)
    files = {
        directory / "Screen.jsx": SCREEN_COMPONENTS_TEMPLATE if use_components else SCREEN_TEMPLATE,
        directory / "task.json": TASK_TEMPLATE,
        directory / "scenarios.js": SCENARIO_COMPONENTS_TEMPLATE if use_components else SCENARIO_TEMPLATE,
    }
    for path, contents in files.items():
        path.write_text(contents, encoding="utf-8")
        typer.echo(f"wrote {path}")


@app.command()
def open(
    ctx: typer.Context,
    file: Path = typer.Argument(
        ...,
        exists=True,
        file_okay=True,
        dir_okay=True,
        readable=True,
        help="Path to the .jsx module or interface directory.",
    ),
    lse_url: str | None = typer.Option(
        None,
        "--lse-url",
        "--base-url",
        envvar="LABEL_STUDIO_URL",
        help="Base URL of the Label Studio instance.",
    ),
    no_open: bool = typer.Option(False, "--no-open", help="Only print the URL."),
) -> None:
    """Open the saved interface from this file's sidecar."""
    file = _resolve_interface_file(file)
    base = _resolve_base_url(ctx, lse_url)
    sidecar_entry = _read_sidecar(file.resolve()).get(base)
    if not sidecar_entry or not sidecar_entry.get("interface_id"):
        typer.echo(f"error: no sidecar entry for {base}. Run `label-studio-sdk interface sync` first.", err=True)
        raise typer.Exit(code=2)
    url = f"{base}/interfaces/{sidecar_entry['interface_id']}/overview"
    typer.echo(url)
    if not no_open:
        webbrowser.open(url)


@app.command()
def doctor(
    ctx: typer.Context,
    lse_url: str | None = typer.Option(
        None,
        "--lse-url",
        "--base-url",
        envvar="LABEL_STUDIO_URL",
        help="Base URL of the Label Studio instance.",
    ),
) -> None:
    """Check local interface development prerequisites."""
    checks: list[tuple[str, bool, str]] = []
    node_bin = _resolve_executable("node")
    npm_bin = _resolve_executable("npm")
    checks.append(("node", node_bin is not None, node_bin or "missing"))
    checks.append(("npm", npm_bin is not None, npm_bin or "missing"))
    token = _resolve_token(ctx)
    checks.append(("LABEL_STUDIO_API_KEY", bool(token), "set" if token else "missing"))

    try:
        cache_dir = _ensure_validator_ready(require_scenario=True)
        checks.append(("validator cache", True, str(cache_dir)))
    except typer.Exit:
        checks.append(("validator cache", False, "not ready"))

    base = _resolve_base_url(ctx, lse_url)
    diagnostics = PreviewAssetCache(base).diagnostics()
    checks.append(("preview cache path", True, str(diagnostics.cache_path)))
    checks.append(("preview origin key", True, diagnostics.origin_key))
    checks.append(
        ("preview protocol", diagnostics.protocol_version == PROTOCOL_VERSION, str(diagnostics.protocol_version))
    )
    checks.append(
        ("preview fingerprint", diagnostics.fingerprint is not None, diagnostics.fingerprint or "no verified cache")
    )
    checks.append(
        (
            "preview last fetch",
            diagnostics.last_successful_fetch is not None,
            diagnostics.last_successful_fetch or "never",
        )
    )
    try:
        response = httpx.get(base, timeout=5.0)
        checks.append(("LSE reachability", response.status_code < 500, f"{base} -> HTTP {response.status_code}"))
    except httpx.HTTPError as exc:
        checks.append(("LSE reachability", False, f"{base} -> {exc}"))

    auth_url = f"{base}/api/current-user/whoami"
    if token:
        try:
            response = httpx.get(auth_url, headers=_auth_headers(token, base_url=base), timeout=5.0)
            checks.append(("API auth", response.status_code < 400, f"{auth_url} -> HTTP {response.status_code}"))
        except httpx.HTTPError as exc:
            checks.append(("API auth", False, f"{auth_url} -> {exc}"))
    else:
        checks.append(("API auth", False, "token missing; not attempted"))

    ok = True
    for name, passed, detail in checks:
        ok = ok and passed
        typer.echo(f"{'OK' if passed else 'FAIL'} {name}: {detail}")
    raise typer.Exit(code=0 if ok else 1)
