"""FIT-3765: `interface validate --quality` runs FIT-3587's Screen design-system and contract check offline."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from label_studio_sdk._extensions.interface import cli as interface_cli

runner = CliRunner()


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


def _module(body: str) -> str:
    """A Screen module the static layers accept, so only the quality check decides the outcome."""
    return (
        body
        + """
function getResults() {
  return [];
}

function parseResults() {
  return { regions: [] };
}

({ default: Screen, specVersion: 1, getResults, parseResults, outputSchema: { type: "object", properties: {} }, paramsSchema: { type: "object", properties: {} } })
"""
    )


# Follows the contract: EditorUI and Interface Components referenced at the point of use, token styles only.
CLEAN_COMPONENT_SCREEN = _module(
    """const LABELS = ["Person", "Vehicle"];

function Screen({ task, regions = [], addRegion, updateRegion, deleteRegion }) {
  const [labels, setLabels] = React.useState([]);
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "var(--spacing-base)", padding: "var(--spacing-base)" }}>
      <EditorUI.Typography variant="title" size="small">Review detections</EditorUI.Typography>
      <InterfaceComponents.LabelPicker labels={LABELS.map((value) => ({ value }))} value={labels} onChange={setLabels} />
      <InterfaceComponents.ImageCanvas src={task?.data?.image || ""} regions={regions} addRegion={addRegion} updateRegion={updateRegion} deleteRegion={deleteRegion} activeLabels={labels} />
    </div>
  );
}
"""
)

# Two contract breaks (a name the sandbox does not serve, an undefined token) and one style warning (a colour literal).
CONTRACT_VIOLATION_SCREEN = _module(
    """function Screen() {
  return (
    <div style={{ padding: "var(--does-not-exist)", background: "#ff5a1f" }}>
      <EditorUI.Bnutton>Go</EditorUI.Bnutton>
    </div>
  );
}
"""
)

# Only overridable style choices: a brand colour and Tailwind-looking classes.
STYLE_ONLY_SCREEN = _module(
    """function Screen() {
  return (
    <div className="flex items-center gap-2 p-4" style={{ background: "#ff5a1f", color: "var(--color-neutral-on-dark-content)" }}>
      Brand header
    </div>
  );
}
"""
)


def _write(tmp_path: Path, code: str) -> Path:
    screen = tmp_path / "Screen.jsx"
    screen.write_text(code, encoding="utf-8")
    return screen


def _validate(*args: str) -> Any:
    return runner.invoke(interface_cli.app, ["validate", *args])


def test_quality_on_clean_component_screen_reports_no_findings(tmp_path: Path) -> None:
    _require_node_and_npm()
    screen = _write(tmp_path, CLEAN_COMPONENT_SCREEN)

    result = _validate(str(screen), "--quality", "--json")

    assert result.exit_code == 0, result.output
    report = _loads_cli_json(result)
    assert report["ok"] is True
    assert report["quality"]["ok"] is True
    assert report["quality"]["errors"] == []
    assert report["quality"]["warnings"] == []


def test_quality_reports_contract_errors_separately_from_style_warnings(tmp_path: Path) -> None:
    _require_node_and_npm()
    screen = _write(tmp_path, CONTRACT_VIOLATION_SCREEN)

    result = _validate(str(screen), "--quality", "--json")

    assert result.exit_code == 1, result.output
    report = _loads_cli_json(result)
    quality = report["quality"]
    assert quality["ok"] is False
    assert {finding["rule"] for finding in quality["errors"]} == {"unknown-component", "unknown-token"}
    assert all(finding["severity"] == "error" and finding["overridable"] is False for finding in quality["errors"])
    assert [finding["rule"] for finding in quality["warnings"]] == ["color-literal"]
    assert all(finding["severity"] == "warning" and finding["overridable"] is True for finding in quality["warnings"])
    unknown = next(finding for finding in quality["errors"] if finding["rule"] == "unknown-component")
    assert unknown["subject"] == "EditorUI.Bnutton"
    assert unknown["line"] == 4
    assert "Button" in (unknown.get("fix") or unknown["message"])


def test_quality_style_warnings_alone_do_not_fail(tmp_path: Path) -> None:
    _require_node_and_npm()
    screen = _write(tmp_path, STYLE_ONLY_SCREEN)

    result = _validate(str(screen), "--quality", "--json")

    assert result.exit_code == 0, result.output
    quality = _loads_cli_json(result)["quality"]
    assert quality["ok"] is True
    assert quality["errors"] == []
    assert {finding["rule"] for finding in quality["warnings"]} == {"color-literal", "tailwind-class"}


def test_validate_without_quality_skips_the_check(tmp_path: Path) -> None:
    _require_node_and_npm()
    screen = _write(tmp_path, CONTRACT_VIOLATION_SCREEN)

    result = _validate(str(screen), "--json")

    assert result.exit_code == 0, result.output
    assert "quality" not in _loads_cli_json(result)


def test_quality_human_output_lists_contract_errors_and_style_warnings(tmp_path: Path) -> None:
    _require_node_and_npm()
    screen = _write(tmp_path, CONTRACT_VIOLATION_SCREEN)

    result = _validate(str(screen), "--quality")

    assert result.exit_code == 1
    output = result.output
    assert "quality: 2 contract errors, 1 style warning" in output
    assert "error [contract/unknown-component] line 4:" in output
    assert "error [contract/unknown-token]" in output
    assert "warn  [style/color-literal]" in output
    assert output.index("[contract/") < output.index("[style/")


def test_quality_runs_when_static_validation_fails(tmp_path: Path) -> None:
    _require_node_and_npm()
    screen = _write(tmp_path, "function Screen() { return <EditorUI.Bnutton>Go</EditorUI.Bnutton>; }\n")

    result = _validate(str(screen), "--quality", "--json")

    assert result.exit_code == 1
    report = _loads_cli_json(result)
    assert report["ok"] is False
    assert [finding["rule"] for finding in report["quality"]["errors"]] == ["unknown-component"]


def test_bundled_screen_ds_rules_match_monorepo_generated_rules() -> None:
    """The SDK ships a copy of the rule table; regenerate it with build-screen-ds-lint.mjs when the table changes."""
    _require_node_and_npm()
    rules_json = _find_monorepo_path(
        "services/lse/web/libs/interface-skills/src/screen-ds/screen-ds-rules.generated.json"
    )
    if rules_json is None:
        # Monorepo CI (sdk_pytest.yaml) checks this file out, so a miss there fails instead of passing silently; only
        # the public label-studio-sdk repo, which has no frontend tree, skips.
        if _find_monorepo_path("services/lse/web/apps/local-playground/src") is not None:
            pytest.fail(
                "screen-ds-rules.generated.json is missing from a monorepo checkout: add it to the sdk_pytest.yaml "
                "sparse-checkout"
            )
        pytest.skip("screen-ds-rules.generated.json not present in the SDK-only repo")

    runtime_dir = interface_cli._ensure_validator_ready()
    bundle = runtime_dir / "screen-ds-lint.mjs"
    assert bundle.is_file(), "screen-ds-lint.mjs must be installed in the validator runtime dir"
    probe = f"""
import {{ SCREEN_DS_RULES }} from {json.dumps(bundle.as_uri())};
process.stdout.write(JSON.stringify(SCREEN_DS_RULES));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", probe], capture_output=True, text=True, check=True
    )

    assert json.loads(proc.stdout) == json.loads(rules_json.read_text(encoding="utf-8")), (
        "screen-ds-lint.mjs is stale: run "
        "`bun libs/label-studio-sdk/src/label_studio_sdk/_extensions/interface/validator/build-screen-ds-lint.mjs`"
    )
