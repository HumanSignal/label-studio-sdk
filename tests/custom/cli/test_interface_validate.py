from __future__ import annotations

import json
import shutil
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
    stripped = raw.lstrip()
    if not stripped.startswith("{"):
        brace = raw.find("{")
        if brace != -1:
            raw = raw[brace:]
    return json.loads(raw)


def test_validate_recognizes_image_canvas_enum_array_as_spatial_per_region(tmp_path: Path) -> None:
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(
        """
const BBOX_FROM_NAME = "label";
const TO_NAME = "image";
const LABELS = [{ id: "tumor", name: "Tumor", color: "#ef4444" }];

function MedicalScreen({ task, regions = [] }) {
  const { ImageCanvas } = window.InterfaceComponents;
  return <ImageCanvas src={task?.data?.image || ""} labels={LABELS} tools={["rectangle"]} regions={regions} />;
}

function getResults(regions = []) {
  return window.InterfaceComponents.ImageCanvas.toImageResults(regions, {
    fromName: BBOX_FROM_NAME,
    toName: TO_NAME,
  });
}

function parseResults(results = []) {
  return {
    regions: window.InterfaceComponents.ImageCanvas.fromImageResults(results),
    relations: [],
  };
}

({
  default: MedicalScreen,
  paramsSchema: { type: "object", properties: {} },
  outputSchema: {
    type: "object",
    properties: {
      label: { type: "array", items: { type: "string", enum: ["Tumor"] } },
    },
  },
  getResults,
  parseResults,
})
""",
        encoding="utf-8",
    )

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert result.exit_code == 0, result.output
    report = _loads_cli_json(result)
    assert report["ok"] is True
    assert report["errors"] == []


def test_validate_recognizes_scene3d_canvas_enum_array_as_spatial_per_region(tmp_path: Path) -> None:
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(
        """
const FROM_NAME = "cuboids";
const TO_NAME = "pointCloud";

function LidarScreen({ task, regions = [] }) {
  const { Scene3DCanvas } = window.InterfaceComponents;
  return <Scene3DCanvas data={task?.data?.pointCloud} regions={regions} />;
}

function getResults(regions = []) {
  return window.InterfaceComponents.Scene3DCanvas.toScene3DResults(regions, {
    fromName: FROM_NAME,
    toName: TO_NAME,
  });
}

function parseResults(results = []) {
  return {
    regions: window.InterfaceComponents.Scene3DCanvas.fromScene3DResults(results),
    relations: [],
  };
}

({
  default: LidarScreen,
  paramsSchema: { type: "object", properties: {} },
  outputSchema: {
    type: "object",
    properties: {
      cuboids: { type: "array", items: { type: "string", enum: ["Vehicle", "Pedestrian"] } },
    },
  },
  getResults,
  parseResults,
})
""",
        encoding="utf-8",
    )

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert result.exit_code == 0, result.output
    report = _loads_cli_json(result)
    assert report["ok"] is True
    assert report["errors"] == []


def test_validate_rejects_broken_round_trip_that_drops_label_value(tmp_path: Path) -> None:
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(
        """
function BrokenScreen() {
  return null;
}

function getResults(regions = []) {
  return (regions || []).map((r) => ({
    id: r.id,
    from_name: "sentiment",
    to_name: "data",
    type: "choices",
    value: { choices: ["WRONG"] },
  }));
}

function parseResults(results = []) {
  return {
    regions: (results || []).map((r, i) => ({
      id: r.id || `r-${i}`,
      type: "choices",
      labels: r.value?.choices || [],
      colors: [],
      score: null,
      hidden: false,
      locked: false,
      selected: false,
      parentId: null,
      text: "",
    })),
    relations: [],
  };
}

({
  default: BrokenScreen,
  paramsSchema: { type: "object", properties: {} },
  outputSchema: {
    type: "object",
    properties: {
      sentiment: { type: "string", enum: ["Positive", "Negative"] },
    },
  },
  getResults,
  parseResults,
})
""",
        encoding="utf-8",
    )

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert result.exit_code == 1
    report = _loads_cli_json(result)
    assert report["ok"] is False
    assert any("round-trip" in err["message"].lower() for err in report["errors"])


def test_validate_rejects_double_wrapped_and_incomplete_sibling_task_json(tmp_path: Path) -> None:
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(
        """
function VisualRanker({ task }) {
  const prompt = getField(task.data, "prompt") || "";
  const images = getField(task.data, "images") || [];
  return <div>{prompt} ({images.length})</div>;
}

({
  default: VisualRanker,
  paramsSchema: {
    type: "object",
    properties: {
      promptField: { type: "dataField", default: "prompt" },
      imagesField: { type: "dataField", default: "images" },
    },
  },
  inputSchema: {
    type: "object",
    required: ["prompt", "images"],
    properties: {
      prompt: { type: "string" },
      images: { type: "array", items: { type: "string" } },
    },
  },
  outputSchema: {
    type: "object",
    properties: {
      ranking: { type: "object" },
    },
  },
  getResults: () => [],
  parseResults: () => ({ regions: [], relations: [] }),
})
""",
        encoding="utf-8",
    )

    task_file = tmp_path / "task.json"
    task_file.write_text(
        json.dumps({"data": {"prompt": "Rank these", "images": ["a.png", "b.png"]}}),
        encoding="utf-8",
    )
    wrapped_res = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert wrapped_res.exit_code == 1
    wrapped_report = _loads_cli_json(wrapped_res)
    assert wrapped_report["ok"] is False
    assert any('not wrapped in { "data"' in err["message"] for err in wrapped_report["errors"])

    task_file.write_text(json.dumps({"prompt": "Rank these"}), encoding="utf-8")
    missing_res = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert missing_res.exit_code == 1
    missing_report = _loads_cli_json(missing_res)
    assert missing_report["ok"] is False
    assert any(
        "missing required task paths" in err["message"].lower() and "images" in err["message"]
        for err in missing_report["errors"]
    )

    task_file.write_text(json.dumps({"prompt": "Rank these", "images": ["a.png", "b.png"]}), encoding="utf-8")
    ok_res = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert ok_res.exit_code == 0, ok_res.output
    assert _loads_cli_json(ok_res)["ok"] is True

    # Empty `{}` task.json (e.g., pulled from an interface with empty data_sample) warns instead of failing.
    task_file.write_text("{}", encoding="utf-8")
    empty_res = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert empty_res.exit_code == 0, empty_res.output
    empty_report = _loads_cli_json(empty_res)
    assert empty_report["ok"] is True
    assert empty_report["errors"] == []
    assert any(
        w["stage"] == "task-data" and "empty ({})" in w["message"] and "prompt" in w["message"]
        for w in empty_report["warnings"]
    )


def test_validate_infers_to_name_per_field_from_get_results(tmp_path: Path) -> None:
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(
        """
function MultiTargetScreen() {
  return <div />;
}

function getResults(regions = []) {
  const out = [];
  for (const r of regions || []) {
    if (r.type === "rectanglelabels") {
      out.push({
        id: r.id,
        from_name: "boxes",
        to_name: "data",
        type: "rectanglelabels",
        value: {
          x: Number(r._x),
          y: Number(r._y),
          width: Number(r._width),
          height: Number(r._height),
          rectanglelabels: r.labels || [],
        },
      });
    } else if (r.type === "choices") {
      out.push({
        id: r.id,
        from_name: "verdict",
        to_name: r._toName || "data",
        type: "choices",
        value: { choices: r.labels || [] },
      });
    } else if (r.type === "labels") {
      out.push({
        id: r.id,
        from_name: "evidence",
        to_name: r._toName || "data",
        type: "labels",
        value: r._rawValue,
      });
    }
  }
  return out;
}

function parseResults(results = []) {
  const regions = [];
  for (const r of results || []) {
    if (r.from_name === "boxes" && r.type === "rectanglelabels") {
      regions.push({
        id: r.id,
        type: "rectanglelabels",
        labels: r.value?.rectanglelabels || [],
        _x: Number(r.value?.x),
        _y: Number(r.value?.y),
        _width: Number(r.value?.width),
        _height: Number(r.value?.height),
      });
    } else if (r.from_name === "verdict" && r.type === "choices") {
      regions.push({
        id: r.id,
        type: "choices",
        labels: r.value?.choices || [],
        _toName: r.to_name || "conversation",
      });
    } else if (r.from_name === "evidence" && r.type === "labels" && Array.isArray(r.value)) {
      regions.push({
        id: r.id,
        type: "labels",
        labels: r.value,
        _toName: r.to_name || "conversation",
        _rawValue: r.value,
      });
    }
  }
  return { regions, relations: [] };
}

({
  default: MultiTargetScreen,
  inputSchema: {
    type: "object",
    properties: {
      imageField: { type: "dataField", default: "image" },
    },
  },
  outputSchema: {
    type: "object",
    properties: {
      boxes: { type: "array", items: { type: "string", enum: ["Person"] } },
      verdict: { type: "string", enum: ["good", "poor"] },
      evidence: { type: "array", items: { type: "string" } },
    },
  },
  getResults,
  parseResults,
})
""",
        encoding="utf-8",
    )

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert result.exit_code == 0, result.output
    report = _loads_cli_json(result)
    assert report["ok"] is True
    assert report["errors"] == []


def test_validate_succeeds_on_multi_control_image_bbox_fixture() -> None:
    _require_node_and_npm()
    fixture = _find_monorepo_path(
        "services/lse/web/apps/labelstudio/src/pages/Interfaces/__tests__/fixtures/multi-control-image-bbox-valid.jsx"
    )
    if fixture is None:
        pytest.skip("multi-control-image-bbox-valid.jsx not present in sparse/SDK-only checkout")

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(fixture)])
    assert result.exit_code == 0, result.output
    report = _loads_cli_json(result)
    assert report["ok"] is True
    assert report["errors"] == []


PAIRWISE_CRITERIA_SCREEN = """
const CHOICES = ["item1", "item2", "tie", "na"];

function Screen() {
  return null;
}

function getResults(regions = []) {
  return (regions || [])
    .filter((r) => r.type === "criterion")
    .map((r) => ({
      id: r.id,
      from_name: "criteria",
      to_name: "image",
      type: "__RESULT_TYPE__",
      value: { __RESULT_TYPE__: [r.choice], criterionId: r.criterionId },
    }));
}

function parseResults(results = []) {
  return {
    regions: (results || [])
      .filter((r) => r.from_name === "criteria")
      .map((r, i) => ({
        id: r.id || `c-${i}`,
        type: "criterion",
        choice: (r.value?.__RESULT_TYPE__ || r.value?.choices || r.value?.labels || [r.value?.choice])[0],
        criterionId: r.value?.criterionId,
      })),
    relations: [],
  };
}

({
  default: Screen,
  paramsSchema: { type: "object", properties: {} },
  outputSchema: {
    type: "object",
    properties: {
      criteria: {
        type: "array",
        items: {
          type: "object",
          properties: {
            choice: { type: "string", enum: CHOICES },
            criterionId: { type: "string" },
          },
        },
      },
    },
  },
  getResults,
  parseResults,
})
"""


def test_validate_flags_choices_on_an_array_of_object_field_like_submit_does(tmp_path: Path) -> None:
    """FIT-3891: the server rejects a "choices" result on an unmarked array-of-object field (it expects "labels");
    `interface validate` must report it before a real submit."""
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(PAIRWISE_CRITERIA_SCREEN.replace("__RESULT_TYPE__", "choices"), encoding="utf-8")

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])

    report = _loads_cli_json(result)
    assert result.exit_code == 1, report
    assert any('has type "choices" but expected "labels"' in err["message"] for err in report["errors"]), report


def test_validate_accepts_labels_on_an_array_of_object_field(tmp_path: Path) -> None:
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(PAIRWISE_CRITERIA_SCREEN.replace("__RESULT_TYPE__", "labels"), encoding="utf-8")

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])

    report = _loads_cli_json(result)
    assert not any("but expected" in err["message"] for err in report["errors"]), report


def test_validate_flags_choices_when_from_name_and_type_are_constants(tmp_path: Path) -> None:
    """FIT-3891: generated Screens often build from_name/type from constants; the check reads what getResults actually
    emits (runtime probe), not the source text, so this shape is caught too."""
    _require_node_and_npm()
    source = PAIRWISE_CRITERIA_SCREEN.replace("__RESULT_TYPE__", "choices")
    source = 'const CRITERIA_FIELD = "criteria";\nconst RESULT_TYPE = "choices";\n' + source
    source = source.replace('from_name: "criteria"', "from_name: CRITERIA_FIELD").replace(
        'type: "choices"', "type: RESULT_TYPE"
    )
    assert "from_name: CRITERIA_FIELD" in source and "type: RESULT_TYPE" in source
    screen = tmp_path / "Screen.jsx"
    screen.write_text(source, encoding="utf-8")

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])

    report = _loads_cli_json(result)
    assert result.exit_code == 1, report
    assert any('has type "choices" but expected "labels"' in err["message"] for err in report["errors"]), report
