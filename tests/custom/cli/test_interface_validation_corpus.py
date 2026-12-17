"""FIT-4014: `interface validate` reaches the verdict every other validation surface reaches on the shared corpus.

``services/lse/web/libs/interface-contract/src/validation/corpus/cases.json`` lists Screens with the exact error and
warning codes web Save, Preview, the Interfaces agent and the SDK must all report. The web side runs the same file in
``validation-corpus.test.ts`` and ``iframe-bootstrap.test.ts``; this test runs it through the SDK CLI.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from label_studio_sdk._extensions.interface import cli as interface_cli

runner = CliRunner()

CORPUS = "services/lse/web/libs/interface-contract/src/validation/corpus"


def _find_monorepo_path(relative: str) -> Path | None:
    """Locate a monorepo path when running inside hs-platform; return None in sparse/SDK-only CI."""
    start = Path(__file__).resolve()
    for parent in [start, *start.parents]:
        candidate = parent / relative
        if candidate.exists():
            return candidate
    return None


def _corpus_cases() -> list[dict[str, Any]]:
    corpus = _find_monorepo_path(CORPUS)
    if corpus is None:
        return []
    return json.loads((corpus / "cases.json").read_text(encoding="utf-8"))["cases"]


def _loads_cli_json(result: Any) -> dict[str, Any]:
    raw = getattr(result, "stdout", None) or result.output
    if not raw.lstrip().startswith("{"):
        brace = raw.find("{")
        if brace != -1:
            raw = raw[brace:]
    return json.loads(raw)


def test_corpus_is_available_in_monorepo_checkouts() -> None:
    if _find_monorepo_path(CORPUS) is None:
        # Monorepo CI (sdk_pytest.yaml) checks the corpus out, so a miss there fails instead of passing silently; only
        # the public label-studio-sdk repo, which has no frontend tree, skips.
        if _find_monorepo_path("services/lse/web/apps/local-playground/src") is not None:
            pytest.fail(f"{CORPUS} is missing from a monorepo checkout: add it to the sdk_pytest.yaml sparse-checkout")
        pytest.skip("validation corpus not present in the SDK-only repo")
    assert _corpus_cases(), "cases.json lists no cases"


@pytest.mark.parametrize("case", _corpus_cases(), ids=lambda case: case["screen"])
def test_validate_matches_the_shared_corpus(tmp_path: Path, case: dict[str, Any]) -> None:
    if shutil.which("node") is None or shutil.which("npm") is None:
        pytest.skip("node and npm are required for interface validator tests")
    corpus = _find_monorepo_path(CORPUS)
    assert corpus is not None
    screen = tmp_path / "Screen.jsx"
    screen.write_text((corpus / case["screen"]).read_text(encoding="utf-8"), encoding="utf-8")

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])

    report = _loads_cli_json(result)
    # Checks only the SDK runs (task.json, data-field contract) report no `code`; a corpus Screen must not trip them.
    errors = sorted(entry.get("code") or f"sdk-only:{entry['stage']}" for entry in report["errors"])
    warnings = sorted(entry.get("code") or f"sdk-only:{entry['stage']}" for entry in report["warnings"])
    assert {"errors": errors, "warnings": warnings} == {"errors": case["errors"], "warnings": case["warnings"]}, report
    assert result.exit_code == (1 if case["errors"] else 0), report
