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
    regions: window.InterfaceComponents.ImageCanvas.fromImageResults(results).map((r) => ({ colors: [], ...r })),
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
    regions: window.InterfaceComponents.Scene3DCanvas.fromScene3DResults(results).map((r) => ({ colors: [], ...r })),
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


_OWN_TO_NAME_SCREEN = """
const TO_NAME_BY_FIELD = { score_adult: "adult", score_arms: "arms", notes: "rating", verdict: "rating" };

function OwnToNameScreen() {
  return <div />;
}

function getResults(regions = []) {
  return (regions || []).map((r) => ({
    id: r.id,
    from_name: r.fromName,
    to_name: __TO_NAME__,
    type: r.type,
    value: r.value,
  }));
}

function parseResults(results = []) {
  return {
    regions: (results || []).map((r, i) => ({
      id: r.id || "r-" + i,
      type: r.type,
      fromName: r.from_name,
      toName: r.to_name,
      value: r.value,
      labels: [],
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
  default: OwnToNameScreen,
  paramsSchema: { type: "object", properties: {} },
  outputSchema: {
    type: "object",
    properties: {
      score_adult: { type: "number" },
      score_arms: { type: "number" },
      notes: { type: "string" },
      verdict: { type: "string", enum: ["safe", "unsafe"] },
    },
  },
  getResults,
  parseResults,
})
"""


def test_validate_accepts_screen_that_writes_its_own_stable_to_name(tmp_path: Path) -> None:
    """to_name belongs to the screen: the round trip must not require the name it guessed for mock results."""
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(_OWN_TO_NAME_SCREEN.replace("__TO_NAME__", "TO_NAME_BY_FIELD[r.fromName]"), encoding="utf-8")

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert result.exit_code == 0, result.output
    report = _loads_cli_json(result)
    assert report["ok"] is True
    assert report["errors"] == []


def test_validate_rejects_screen_whose_to_name_changes_on_reload(tmp_path: Path) -> None:
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(
        _OWN_TO_NAME_SCREEN.replace("__TO_NAME__", 'r.toName === "first" ? "second" : "first"'), encoding="utf-8"
    )

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert result.exit_code == 1
    report = _loads_cli_json(result)
    assert report["ok"] is False
    assert any("do not remain stable" in err["message"] for err in report["errors"]), report["errors"]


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
// Overlays carry data-region-id so shell relations anchor, as web Save requires (FIT-4014).
function MultiTargetScreen(props) {
  const visible = props.visibleRegions || [];
  return <div>{visible.map((r) => <div key={r.id} data-region-id={r.id} />)}</div>;
}

function getResults(regions = [], relations = []) {
  const out = [];
  for (const rel of relations || []) {
    out.push({ id: rel.id, type: "relation", from_id: rel.node1Id, to_id: rel.node2Id, direction: rel.direction || "right" });
  }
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
        from_name: "citations",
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
        colors: [], score: null, hidden: false, locked: false, selected: false, parentId: null, text: "",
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
        colors: [], score: null, hidden: false, locked: false, selected: false, parentId: null, text: "",
        type: "choices",
        labels: r.value?.choices || [],
        _toName: r.to_name || "conversation",
      });
    } else if (r.from_name === "citations" && r.type === "labels" && Array.isArray(r.value)) {
      regions.push({
        id: r.id,
        colors: [], score: null, hidden: false, locked: false, selected: false, parentId: null, text: "",
        type: "labels",
        labels: r.value,
        _toName: r.to_name || "conversation",
        _rawValue: r.value,
      });
    }
  }
  const relations = (results || [])
    .filter((r) => r.type === "relation")
    .map((r) => ({ id: r.id, node1Id: r.from_id, node2Id: r.to_id, direction: r.direction || "right" }));
  return { regions, relations };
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
      citations: { type: "array", items: { type: "string" } },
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


OPTIONAL_SLOTS_SCREEN = """
function MediaReviewScreen({ task, params }) {
  const text = getField(task.data, params?.textField || "text") || "";
  const videos = ["videoUrl0Field", "videoUrl1Field", "videoUrl2Field", "videoUrl3Field"]
    .map((key, idx) => getField(task.data, params?.[key] || `video_url_${idx}`))
    .filter(Boolean);
  return <div>{text} ({videos.length})</div>;
}

({
  default: MediaReviewScreen,
  paramsSchema: {
    type: "object",
    properties: {
      textField: { type: "dataField", default: "text" },
      videoUrl0Field: { type: "dataField", default: "video_url_0" },
      videoUrl1Field: { type: "dataField", default: "video_url_1" },
      videoUrl2Field: { type: "dataField", default: "video_url_2" },
      videoUrl3Field: { type: "dataField", default: "video_url_3" },
    },
  },
  inputSchema: {
    type: "object",
    properties: {
      textField: { type: "dataField", dataType: "string", default: "text" },
      videoUrl0Field: { type: "dataField", dataType: "string", default: "video_url_0", optional: true },
      videoUrl1Field: { type: "dataField", dataType: "string", default: "video_url_1", optional: true },
      videoUrl2Field: { type: "dataField", dataType: "string", default: "video_url_2", optional: true },
      videoUrl3Field: { type: "dataField", dataType: "string", default: "video_url_3", optional: true },
    },
  },
  outputSchema: {
    type: "object",
    properties: {
      verdict: { type: "string", enum: ["Safe", "Unsafe"] },
    },
  },
  getResults: (regions = []) =>
    (regions || []).map((r) => ({
      id: r.id,
      from_name: "verdict",
      to_name: "text",
      type: "choices",
      value: { choices: r.labels || [] },
    })),
  parseResults: (results = []) => ({
    regions: (results || []).map((r, i) => ({
      id: r.id || `r-${i}`,
      type: "choices",
      labels: r.value?.choices || [],
      colors: [], score: null, hidden: false, locked: false, selected: false, parentId: null, text: "",
    })),
    relations: [],
  }),
})
"""


def test_validate_honors_input_schema_optional_datafields_without_repeating_on_params_schema(tmp_path: Path) -> None:
    """FIT-3951: inputSchema is the single source of truth for optional: true on dataFields.
    A screen with optional numbered slots marked only in inputSchema accepts tasks with partial/zero slots,
    still requires primary content, and still type-checks present optional slots."""
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(OPTIONAL_SLOTS_SCREEN, encoding="utf-8")
    task_file = tmp_path / "task.json"

    # Zero optional slots filled -> passes.
    task_file.write_text(json.dumps({"text": "Post body"}), encoding="utf-8")
    res_zero = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert res_zero.exit_code == 0, res_zero.output
    assert _loads_cli_json(res_zero)["ok"] is True

    # Partial slots filled (video_url_0 only, slots 1-3 omitted) -> passes.
    task_file.write_text(
        json.dumps({"text": "Post body", "video_url_0": "/static/interface-agent-assets/clip.mp4"}),
        encoding="utf-8",
    )
    res_partial = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert res_partial.exit_code == 0, res_partial.output
    assert _loads_cli_json(res_partial)["ok"] is True

    # Missing required primary field -> fails.
    task_file.write_text(
        json.dumps({"video_url_0": "/static/interface-agent-assets/clip.mp4"}),
        encoding="utf-8",
    )
    res_missing = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert res_missing.exit_code == 1
    missing_report = _loads_cli_json(res_missing)
    assert any(
        "missing required task paths" in err["message"].lower() and "text" in err["message"]
        for err in missing_report["errors"]
    ), missing_report

    # Present optional slot with wrong dataType -> fails (matches backend import validation).
    task_file.write_text(json.dumps({"text": "Post body", "video_url_1": 12345}), encoding="utf-8")
    res_bad_type = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert res_bad_type.exit_code == 1
    bad_type_report = _loads_cli_json(res_bad_type)
    assert any("video_url_1" in err["message"] for err in bad_type_report["errors"]), bad_type_report


ALTERNATIVE_INPUTS_SCREEN = OPTIONAL_SLOTS_SCREEN.replace(
    'textField: { type: "dataField", dataType: "string", default: "text" },',
    'textField: { type: "dataField", dataType: "string", default: "text", optional: true, requiredGroup: "media" },',
).replace(
    'videoUrl0Field: { type: "dataField", dataType: "string", default: "video_url_0", optional: true },',
    'videoUrl0Field: { type: "dataField", dataType: "string", default: "video_url_0", optional: true, '
    'requiredGroup: "media" },',
)


def test_validate_requires_one_field_of_a_required_group(tmp_path: Path) -> None:
    """FIT-3996: a task.json with none of a requiredGroup's dataFields fails like backend import does."""
    assert ALTERNATIVE_INPUTS_SCREEN.count('requiredGroup: "media"') == 2
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(ALTERNATIVE_INPUTS_SCREEN, encoding="utf-8")
    task_file = tmp_path / "task.json"

    for data in ({"text": "Post body"}, {"video_url_0": "/static/interface-agent-assets/clip.mp4"}):
        task_file.write_text(json.dumps(data), encoding="utf-8")
        res = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
        assert res.exit_code == 0, res.output

    # An empty task.json ({} from `interface pull`) warns instead of failing, like a missing required path.
    task_file.write_text("{}", encoding="utf-8")
    res_empty = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
    assert res_empty.exit_code == 0, res_empty.output
    empty_report = _loads_cli_json(res_empty)
    assert any(
        "task.json is empty" in warning["message"] and "text or video_url_0" in warning["message"]
        for warning in empty_report.get("warnings", [])
    ), empty_report

    for data in ({"video_url_1": "/static/interface-agent-assets/clip.mp4"}, {"text": "  ", "video_url_0": None}):
        task_file.write_text(json.dumps(data), encoding="utf-8")
        res = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
        assert res.exit_code == 1, res.output
        report = _loads_cli_json(res)
        assert any(
            "at least one of the task paths text or video_url_0" in err["message"] for err in report["errors"]
        ), report


def test_validate_rejects_required_false_and_params_only_optional_datafields(tmp_path: Path) -> None:
    """FIT-3951: required: false is ignored by backend import validation, and paramsSchema-only
    optional: true is invisible to import validation. Both must fail SDK validation."""
    _require_node_and_npm()

    # Case 1: required: false on inputSchema dataField.
    req_false_screen = tmp_path / "req_false" / "Screen.jsx"
    req_false_screen.parent.mkdir()
    req_false_screen.write_text(
        OPTIONAL_SLOTS_SCREEN.replace(
            'videoUrl0Field: { type: "dataField", dataType: "string", default: "video_url_0", optional: true },',
            'videoUrl0Field: { type: "dataField", dataType: "string", default: "video_url_0", required: false },',
        ),
        encoding="utf-8",
    )
    (req_false_screen.parent / "task.json").write_text(json.dumps({"text": "Post body"}), encoding="utf-8")
    res_req_false = runner.invoke(interface_cli.app, ["validate", "--json", str(req_false_screen)])
    assert res_req_false.exit_code == 1
    req_false_report = _loads_cli_json(res_req_false)
    assert any(
        "required: false" in err["message"] and "optional: true" in err["message"] for err in req_false_report["errors"]
    ), req_false_report
    assert any(
        "missing required task paths" in err["message"].lower() and "video_url_0" in err["message"]
        for err in req_false_report["errors"]
    ), req_false_report

    # Case 2: optional: true on paramsSchema only, omitted on inputSchema.
    params_only_screen = tmp_path / "params_only" / "Screen.jsx"
    params_only_screen.parent.mkdir()
    params_only_screen.write_text(
        OPTIONAL_SLOTS_SCREEN.replace(
            'videoUrl0Field: { type: "dataField", default: "video_url_0" },',
            'videoUrl0Field: { type: "dataField", default: "video_url_0", optional: true },',
        ).replace(
            'videoUrl0Field: { type: "dataField", dataType: "string", default: "video_url_0", optional: true },',
            'videoUrl0Field: { type: "dataField", dataType: "string", default: "video_url_0" },',
        ),
        encoding="utf-8",
    )
    (params_only_screen.parent / "task.json").write_text(json.dumps({"text": "Post body"}), encoding="utf-8")
    res_params_only = runner.invoke(interface_cli.app, ["validate", "--json", str(params_only_screen)])
    assert res_params_only.exit_code == 1
    params_only_report = _loads_cli_json(res_params_only)
    assert any(
        "paramsSchema.videoUrl0Field" in err["message"] and "inputSchema.videoUrl0Field" in err["message"]
        for err in params_only_report["errors"]
    ), params_only_report
    assert any(
        "missing required task paths" in err["message"].lower() and "video_url_0" in err["message"]
        for err in params_only_report["errors"]
    ), params_only_report


def test_validate_document_ocr_system_template_accepts_pdf_only_sample(tmp_path: Path) -> None:
    """FIT-3951: shipped templates mark optional: true in inputSchema only (e.g. document-ocr pagesField).
    SDK validate must pass with its own sample.json that omits optional pages."""
    _require_node_and_npm()
    tmpl_dir = _find_monorepo_path(
        "services/lse/label_studio_enterprise/lse_interfaces/system_template_catalog/document-ocr"
    )
    if tmpl_dir is None:
        pytest.skip("document-ocr system template not present in sparse/SDK-only checkout")
    shutil.copy(tmpl_dir / "Screen.jsx", tmp_path / "Screen.jsx")
    shutil.copy(tmpl_dir / "sample.json", tmp_path / "task.json")

    res = runner.invoke(interface_cli.app, ["validate", "--json", str(tmp_path / "Screen.jsx")])
    report = _loads_cli_json(res)
    assert not any(err.get("stage") == "task-data" for err in report["errors"]), report


def _image_screen(body: str) -> str:
    return (
        body
        + """
function getResults() {
  return [];
}

function parseResults() {
  return { regions: [], relations: [] };
}

({
  default: Screen,
  paramsSchema: { type: "object", properties: {} },
  outputSchema: { type: "object", properties: {} },
  getResults,
  parseResults,
})
"""
    )


def test_validate_rejects_unbounded_hand_rolled_image_pan_setter(tmp_path: Path) -> None:
    """FIT-3970: a local keypoint screen that hand-rolls setPan({ x: start.x + e.clientX - originX, ... })
    without clamping lets users drag the image completely off-canvas; `interface validate` must catch it."""
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(
        _image_screen(
            """
function Screen(props) {
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const startPan = (event) => {
    const originX = event.clientX;
    const originY = event.clientY;
    const start = { x: pan.x, y: pan.y };
    const move = (e) => {
      setPan({ x: start.x + e.clientX - originX, y: start.y + e.clientY - originY });
    };
    window.addEventListener("pointermove", move);
  };
  return (
    <div onPointerDown={startPan} style={{ position: "relative", overflow: "hidden" }}>
      <img src={props.task?.data?.image || ""} alt="" style={{ transform: `translate(${pan.x}px, ${pan.y}px)` }} />
    </div>
  );
}
"""
        ),
        encoding="utf-8",
    )

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])

    report = _loads_cli_json(result)
    assert result.exit_code == 1, report
    assert any(err["stage"] == "pan-bounds" for err in report["errors"]), report


def test_validate_rejects_unbounded_three_arg_pan_view(tmp_path: Path) -> None:
    """FIT-3939 / FIT-3970: old 3-arg panView(view, dx, dy) without viewport/fitted dimensions lets the image
    leave the canvas; `interface validate` must reject it."""
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(
        _image_screen(
            """
function panView(view, dx, dy) {
  return { ...view, x: view.x + dx, y: view.y + dy };
}
function Screen(props) {
  const [view, setView] = useState({ scale: 1, x: 0, y: 0 });
  const onMove = (ev) => {
    setView((v) => panView(v, ev.movementX, ev.movementY));
  };
  return (
    <div onPointerMove={onMove} style={{ position: "relative", overflow: "hidden" }}>
      <img src={props.task?.data?.image || ""} alt="" />
    </div>
  );
}
"""
        ),
        encoding="utf-8",
    )

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])

    report = _loads_cli_json(result)
    assert result.exit_code == 1, report
    assert any(err["stage"] == "pan-bounds" for err in report["errors"]), report


def test_validate_accepts_bounded_pan_view_and_clamped_pan_handlers(tmp_path: Path) -> None:
    """FIT-3970: bounded 6-arg panView, clamped setPan, and native scrollLeft/scrollTop panning must pass."""
    _require_node_and_npm()
    bounded_pan_view = _image_screen(
        """
function panView(view, dx, dy, viewportEl, fittedWidth, fittedHeight) {
  const box = viewportEl?.getBoundingClientRect?.();
  if (!box || !(box.width > 0) || !(box.height > 0) || !(fittedWidth > 0) || !(fittedHeight > 0)) {
    return { ...view, x: view.x + dx, y: view.y + dy };
  }
  const clampAxis = (delta, pos, content, size) => {
    const toStart = 0 - pos;
    const toEnd = size - (pos + content);
    return Math.max(Math.min(0, toStart, toEnd), Math.min(Math.max(0, toStart, toEnd), delta));
  };
  return {
    ...view,
    x: view.x + clampAxis(dx, view.x, fittedWidth * view.scale, box.width),
    y: view.y + clampAxis(dy, view.y, fittedHeight * view.scale, box.height),
  };
}
function Screen(props) {
  const viewportRef = useRef(null);
  const [view, setView] = useState({ scale: 1, x: 0, y: 0 });
  const fitted = { width: 800, height: 600 };
  const onMove = (ev) => {
    const dx = ev.movementX;
    const dy = ev.movementY;
    setView((v) => panView(v, dx, dy, viewportRef.current, fitted.width, fitted.height));
  };
  return (
    <div ref={viewportRef} onPointerMove={onMove} style={{ position: "relative", overflow: "hidden" }}>
      <img src={props.task?.data?.image || ""} alt="" />
    </div>
  );
}
"""
    )
    clamped_custom_pan = _image_screen(
        """
function clampPan(nextPan, dispW, dispH, vpW, vpH) {
  const maxX = Math.abs(vpW - dispW) / 2;
  const maxY = Math.abs(vpH - dispH) / 2;
  return {
    x: Math.max(-maxX, Math.min(maxX, nextPan.x)),
    y: Math.max(-maxY, Math.min(maxY, nextPan.y)),
  };
}
function Screen(props) {
  const [pan, setPan] = useState({ x: 0, y: 0 });
  const startPan = (event) => {
    const originX = event.clientX;
    const originY = event.clientY;
    const start = { x: pan.x, y: pan.y };
    const move = (e) => {
      setPan(clampPan({ x: start.x + e.clientX - originX, y: start.y + e.clientY - originY }, 800, 600, 800, 600));
    };
    window.addEventListener("pointermove", move);
  };
  return (
    <div onPointerDown={startPan}>
      <img src={props.task?.data?.image || ""} alt="" />
    </div>
  );
}
"""
    )
    scroll_pan = _image_screen(
        """
function Screen(props) {
  const boxRef = useRef(null);
  const [panStart, setPanStart] = useState({ x: 0, y: 0, scrollLeft: 0, scrollTop: 0 });
  const onDown = (e) => setPanStart({ x: e.clientX, y: e.clientY, scrollLeft: boxRef.current?.scrollLeft || 0, scrollTop: boxRef.current?.scrollTop || 0 });
  const onMove = (e) => {
    if (!boxRef.current) return;
    boxRef.current.scrollLeft = panStart.scrollLeft - (e.clientX - panStart.x);
    boxRef.current.scrollTop = panStart.scrollTop - (e.clientY - panStart.y);
  };
  return (
    <div ref={boxRef} onMouseDown={onDown} onMouseMove={onMove}>
      <img src={props.task?.data?.image || ""} alt="" />
    </div>
  );
}
"""
    )
    for name, src in [
        ("BoundedPanView.jsx", bounded_pan_view),
        ("ClampedCustomPan.jsx", clamped_custom_pan),
        ("ScrollPan.jsx", scroll_pan),
    ]:
        screen = tmp_path / name
        screen.write_text(src, encoding="utf-8")
        result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])
        report = _loads_cli_json(result)
        # These pan-only stubs keep view state in useState and never write an annotation, so the persistence
        # layer (FIT-4000, tested on its own below) flags them; everything else must pass.
        other_errors = [err for err in report["errors"] if err["stage"] != "persistence"]
        assert not other_errors, f"{name}: {report}"


def _verdict_screen(body: str) -> str:
    """A one-question choices Screen; ``body`` supplies ``function Screen(props)``."""
    return (
        body
        + """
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
        .map((r) => ({ id: FROM_NAME, choices: r.value.choices })),
      relations: [],
    };
  },
})
"""
    )


def _persistence_errors(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [err for err in report["errors"] if err["stage"] == "persistence"]


def test_validate_rejects_answers_kept_only_in_local_state(tmp_path: Path) -> None:
    """FIT-4000: the web Save rejects a Screen whose answers live only in useState; `interface validate` must too,
    or an interface that works locally fails to save in Create Interface."""
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(
        _verdict_screen(
            """
function Screen(props) {
  const [verdict, setVerdict] = useState(null);
  return <button onClick={() => setVerdict("Yes")}>{verdict || "Choose"}</button>;
}
"""
        ),
        encoding="utf-8",
    )

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])

    report = _loads_cli_json(result)
    assert result.exit_code == 1, report
    assert _persistence_errors(report), report


def test_validate_accepts_shell_callbacks_passed_to_a_component(tmp_path: Path) -> None:
    """FIT-4000: view state in useState is fine when a component owning the answers gets the shell callbacks."""
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(
        _verdict_screen(
            """
function Pager() {
  const [page, setPage] = useState(0);
  return <button onClick={() => setPage(page + 1)}>Page {page + 1}</button>;
}
function VerdictPicker({ regions = [], onAdd }) {
  return <button onClick={() => onAdd({ id: "verdict", choices: ["Yes"] })}>Yes</button>;
}
function Screen(props) {
  return (
    <div>
      <Pager />
      <VerdictPicker regions={props.regions} onAdd={props.addRegion} />
    </div>
  );
}
"""
        ),
        encoding="utf-8",
    )

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])

    report = _loads_cli_json(result)
    assert not _persistence_errors(report), report


def test_validate_accepts_shell_callbacks_forwarded_by_a_wire_helper(tmp_path: Path) -> None:
    """FIT-4000 review: multi-canvas recipes (TranscriptScreen, MultiStreamScreen) keep activeLabels in useState and
    forward the shell callbacks as object properties spread onto each canvas."""
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(
        _verdict_screen(
            """
function VerdictPicker({ onAddRegion }) {
  return <button onClick={() => onAddRegion({ id: "verdict", choices: ["Yes"] })}>Yes</button>;
}
function Screen(props) {
  const [activeLabels, setActiveLabels] = React.useState(["Yes"]);
  const wire = () => ({
    regions: props.regions,
    onAddRegion: props.addRegion,
    onUpdateRegion: props.updateRegion,
    onDeleteRegion: props.deleteRegion,
  });
  return (
    <div>
      <button onClick={() => setActiveLabels(["No"])}>{activeLabels.join(", ")}</button>
      <VerdictPicker {...wire()} />
    </div>
  );
}
"""
        ),
        encoding="utf-8",
    )

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])

    report = _loads_cli_json(result)
    assert not _persistence_errors(report), report


def test_validate_accepts_apply_region_transaction_mutations(tmp_path: Path) -> None:
    """FIT-4000 review: applyRegionTransaction / updateRegions / deleteRegions are shell mutations too."""
    _require_node_and_npm()
    screen = tmp_path / "Screen.jsx"
    screen.write_text(
        _verdict_screen(
            """
function Screen(props) {
  const [tool, setTool] = useState("box");
  const commit = (command) => {
    if (!props.applyRegionTransaction) return;
    props.applyRegionTransaction(command);
  };
  return <button onClick={() => commit({ ops: [], tool })}>Apply</button>;
}
"""
        ),
        encoding="utf-8",
    )

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(screen)])

    report = _loads_cli_json(result)
    assert not _persistence_errors(report), report


@pytest.mark.parametrize("module_file", ["Screen.jsx", "Scene.components.jsx"])
def test_validate_lidar_system_template_has_no_persistence_error(tmp_path: Path, module_file: str) -> None:
    """FIT-4000 review: the lidar template mutates regions only through props.applyRegionTransaction."""
    _require_node_and_npm()
    tmpl_dir = _find_monorepo_path(
        "services/lse/label_studio_enterprise/lse_interfaces/system_template_catalog/lidar-scene-annotation"
    )
    if tmpl_dir is None:
        pytest.skip("lidar-scene-annotation system template not present in sparse/SDK-only checkout")
    shutil.copy(tmpl_dir / module_file, tmp_path / "Screen.jsx")
    shutil.copy(tmpl_dir / "task.json", tmp_path / "task.json")

    result = runner.invoke(interface_cli.app, ["validate", "--json", str(tmp_path / "Screen.jsx")])

    report = _loads_cli_json(result)
    assert not _persistence_errors(report), report
