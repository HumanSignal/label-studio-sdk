"""FIT-4014: `interface validate` runs the same checks as web Save, Preview and the Interfaces agent, from one
shared implementation.

The checks live in ``services/lse/web/libs/interface-contract/src/validation/``. The SDK ships them as a generated
bundle (``interface-validation.mjs``); these tests fail when the SDK stops running a check that Save runs, or when the
bundle no longer matches its source.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from label_studio_sdk._extensions.interface import cli as interface_cli

runner = CliRunner()

SHARED_SOURCE = "services/lse/web/libs/interface-contract/src/validation"
BUNDLE = Path(interface_cli.__file__).resolve().parent / "validator" / "interface-validation.mjs"
REGENERATE = (
    "bun libs/label-studio-sdk/src/label_studio_sdk/_extensions/interface/validator/build-interface-validation.mjs"
)


def _find_monorepo_path(relative: str) -> Path | None:
    """Locate a monorepo path when running inside hs-platform; return None in sparse/SDK-only CI."""
    start = Path(__file__).resolve()
    for parent in [start, *start.parents]:
        candidate = parent / relative
        if candidate.exists():
            return candidate
    return None


def _require_node_and_npm() -> None:
    if shutil.which("node") is None or shutil.which("npm") is None:
        pytest.skip("node and npm are required for interface validator tests")


def _loads_cli_json(result: Any) -> dict[str, Any]:
    raw = getattr(result, "stdout", None) or result.output
    if not raw.lstrip().startswith("{"):
        brace = raw.find("{")
        if brace != -1:
            raw = raw[brace:]
    return json.loads(raw)


def _validate(tmp_path: Path, screen_source: str) -> tuple[int, dict[str, Any]]:
    screen = tmp_path / "Screen.jsx"
    screen.write_text(screen_source, encoding="utf-8")
    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    return result.exit_code, _loads_cli_json(result)


_MODULE_TAIL = """
const FROM_NAME = "verdict";
const TO_NAME = "text";

({
  default: Screen,
  outputSchema: {
    type: "object",
    properties: { verdict: { type: "string", enum: ["Yes", "No"] } },
  },
  getResults(regions = []) {
    return regions
      .filter((r) => r.id === FROM_NAME)
      .map((r) => ({ from_name: FROM_NAME, to_name: TO_NAME, type: "choices", value: { choices: r.choices } }));
  },
  parseResults(results = []) {
    return {
      regions: results
        .filter((r) => r.from_name === FROM_NAME)
        .map((r) => ({ id: FROM_NAME, type: "choices", labels: r.value.choices, choices: r.value.choices, colors: [], score: null, hidden: false, locked: false, selected: false, parentId: null, text: "" })),
      relations: [],
    };
  },
})
"""

# Draws every region from props.regions, ignoring region.hidden / props.visibleRegions. Save rejects this with
# `shell_state_guard_missing`; its <div onClick> without a role or key handler is an `accessibility_basic_check`
# warning.
UNGUARDED_REGIONS_SCREEN = (
    """
function Screen(props) {
  return (
    <div>
      {props.regions.map((region) => (
        <div key={region.id} onClick={() => props.deleteRegion(region.id)}>{region.id}</div>
      ))}
    </div>
  );
}
"""
    + _MODULE_TAIL
)

GUARDED_REGIONS_SCREEN = (
    """
function Screen(props) {
  const visible = props.visibleRegions || [];
  return (
    <div>
      {visible.map((region) => (
        <button key={region.id} onClick={() => !props.readOnly && !region.locked && props.deleteRegion(region.id)}>
          {region.id}
        </button>
      ))}
    </div>
  );
}
"""
    + _MODULE_TAIL
)


def test_validate_reports_a_save_static_check_the_sdk_used_to_skip(tmp_path: Path) -> None:
    """Save rejects Screens that draw hidden regions; `interface validate` must too, with Save's issue code."""
    _require_node_and_npm()

    exit_code, report = _validate(tmp_path, UNGUARDED_REGIONS_SCREEN)

    assert exit_code == 1, report
    assert any(err["stage"] == "shell_state_guard_missing" for err in report["errors"]), report
    assert any(warn["stage"] == "accessibility_basic_check" for warn in report["warnings"]), report


def test_validate_accepts_a_screen_that_honors_region_visibility(tmp_path: Path) -> None:
    _require_node_and_npm()

    exit_code, report = _validate(tmp_path, GUARDED_REGIONS_SCREEN)

    assert not [err for err in report["errors"] if err["stage"] == "shell_state_guard_missing"], report
    assert not [warn for warn in report["warnings"] if warn["stage"] == "accessibility_basic_check"], report
    assert exit_code == 0, report


def test_validate_runs_every_shared_static_check() -> None:
    """The SDK runs the shared check list itself, not a hand-maintained subset of it."""
    source = (BUNDLE.parent / "validate.mjs").read_text(encoding="utf-8")
    assert "runStaticSourceChecks" in source
    assert "runModuleChecks" in source and "runExtendedModuleChecks" in source
    for retired_copy in (
        "function validatePersistentAnnotationState",
        "function validateImagePanBounds",
        "function checkUndefinedComponents",
        "function generateMockLlmOutput",
        "function outputToLsRegions",
        "function validateOutputSchemaConsistency",
        "function validateArrayOfObjectResultTypes",
        "function validateArrayOutputSerialization",
    ):
        assert retired_copy not in source, f"validate.mjs must not keep its own copy: {retired_copy}"


def test_interface_validation_bundle_matches_its_source() -> None:
    """The bundle records a SHA-256 of the folder it was built from; regenerate it when any file there changes."""
    shared = _find_monorepo_path(SHARED_SOURCE)
    if shared is None:
        # Monorepo CI (sdk_pytest.yaml) checks this file out, so a miss there fails instead of passing silently; only
        # the public label-studio-sdk repo, which has no frontend tree, skips.
        if _find_monorepo_path("services/lse/web/apps/local-playground/src") is not None:
            pytest.fail(f"{SHARED_SOURCE} is missing from a monorepo checkout: add it to the sdk_pytest.yaml sparse-checkout")
        pytest.skip("shared validation source not present in the SDK-only repo")

    assert BUNDLE.is_file(), f"{BUNDLE.name} is missing: run `{REGENERATE}`"
    match = re.search(r"^// source-sha256: ([0-9a-f]{64})$", BUNDLE.read_text(encoding="utf-8"), re.M)
    assert match, f"{BUNDLE.name} has no source-sha256 header: run `{REGENERATE}`"
    # Same scheme as build-interface-validation.mjs: every non-test .ts file, sorted by name, as name\0content\0.
    digest = hashlib.sha256()
    for path in sorted(p for p in shared.iterdir() if p.suffix == ".ts" and ".test." not in p.name):
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    expected = digest.hexdigest()
    assert match.group(1) == expected, f"{BUNDLE.name} is stale: run `{REGENERATE}`"


# Regions without the ScreenRegion keys (colors, score, hidden, ...) crash the Outliner; Save rejects them, and before
# FIT-4014 `interface validate` did not check them.
BARE_REGIONS_SCREEN = """
function Screen() {
  return null;
}

({
  default: Screen,
  paramsSchema: { type: "object", properties: {} },
  outputSchema: { type: "object", properties: { verdict: { type: "string", enum: ["Yes", "No"] } } },
  getResults: (regions = []) =>
    regions.map((r) => ({ id: r.id, from_name: "verdict", to_name: "text", type: "choices", value: { choices: r.labels } })),
  parseResults: (results = []) => ({
    regions: results.map((r) => ({ id: r.id, type: "choices", labels: r.value.choices })),
    relations: [],
  }),
})
"""


def test_validate_reports_the_screen_region_contract_like_save(tmp_path: Path) -> None:
    _require_node_and_npm()

    exit_code, report = _validate(tmp_path, BARE_REGIONS_SCREEN)

    assert exit_code == 1, report
    assert [err["stage"] for err in report["errors"]] == ["screen_region_contract_violation"], report


def test_validate_accepts_regions_with_every_screen_region_key(tmp_path: Path) -> None:
    _require_node_and_npm()
    complete = BARE_REGIONS_SCREEN.replace(
        'labels: r.value.choices }))',
        'labels: r.value.choices, colors: [], score: null, hidden: false, locked: false, selected: false, '
        'parentId: null, text: "" }))',
    )

    exit_code, report = _validate(tmp_path, complete)

    assert exit_code == 0, report
