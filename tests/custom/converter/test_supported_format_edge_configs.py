"""Formats reported as supported must convert without error for configs that pass detection.

Regression tests for FIT-3802: COCO with KeyPointLabels lacking ``model_index`` and VOC with
non-box ``Labels`` results (e.g. ``Labels`` + ``Polygon``) were reported as supported but raised.
"""

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from label_studio_sdk.converter import Converter

RECT_KP_NO_MODEL_INDEX = """
<View>
  <Image name="image" value="$image"/>
  <RectangleLabels name="box" toName="image"><Label value="Car"/></RectangleLabels>
  <KeyPointLabels name="kp" toName="image"><Label value="Eye"/></KeyPointLabels>
</View>
"""

RECT_AND_LABELS_POLYGON = """
<View>
  <Image name="image" value="$image"/>
  <RectangleLabels name="box" toName="image"><Label value="Car"/></RectangleLabels>
  <Labels name="lbl" toName="image"><Label value="Road"/></Labels>
  <Polygon name="poly" toName="image"/>
</View>
"""

RECT = {
    "id": "r1",
    "from_name": "box",
    "to_name": "image",
    "type": "rectanglelabels",
    "original_width": 200,
    "original_height": 100,
    "value": {"x": 10, "y": 20, "width": 30, "height": 40, "rotation": 0, "rectanglelabels": ["Car"]},
}
KEYPOINT = {
    "id": "k1",
    "from_name": "kp",
    "to_name": "image",
    "type": "keypointlabels",
    "original_width": 200,
    "original_height": 100,
    "value": {"x": 15, "y": 25, "width": 1, "keypointlabels": ["Eye"]},
}
LABELS_POLYGON = {
    "id": "p1",
    "from_name": "lbl",
    "to_name": "image",
    "type": "labels",
    "original_width": 200,
    "original_height": 100,
    "value": {"points": [[1, 1], [5, 1], [5, 5]], "labels": ["Road"]},
}


def _write_tasks(tmp_path: Path, results) -> Path:
    tasks = [
        {
            "id": 1,
            "data": {"image": "/data/upload/1/a.png"},
            "annotations": [{"id": 1, "result": results, "completed_by": 1}],
        }
    ]
    path = tmp_path / "tasks.json"
    path.write_text(json.dumps(tasks))
    return path


def _converter(config: str, tmp_path: Path) -> Converter:
    return Converter(config=config, project_dir=str(tmp_path), download_resources=False)


def test_coco_keypoints_without_model_index_exports_boxes(tmp_path):
    converter = _converter(RECT_KP_NO_MODEL_INDEX, tmp_path)
    assert "COCO" in converter.supported_formats

    out_dir = tmp_path / "out"
    converter.convert(str(_write_tasks(tmp_path, [RECT, KEYPOINT])), str(out_dir), "COCO", is_dir=False)

    coco = json.loads((out_dir / "result.json").read_text())
    assert [a["bbox"] for a in coco["annotations"]] == [[20.0, 20.0, 60.0, 40.0]]
    assert not any("keypoints" in a for a in coco["annotations"])


def test_voc_skips_results_without_box_coordinates(tmp_path):
    converter = _converter(RECT_AND_LABELS_POLYGON, tmp_path)
    assert "VOC" in converter.supported_formats

    out_dir = tmp_path / "out"
    converter.convert(str(_write_tasks(tmp_path, [RECT, LABELS_POLYGON])), str(out_dir), "VOC", is_dir=False)

    xml_files = list((out_dir / "Annotations").glob("*.xml"))
    assert len(xml_files) == 1
    objects = ET.parse(xml_files[0]).getroot().findall("object")
    assert [o.findtext("name") for o in objects] == ["Car"]
    box = objects[0].find("bndbox")
    assert [box.findtext(k) for k in ("xmin", "ymin", "xmax", "ymax")] == ["20", "20", "80", "60"]


@pytest.mark.parametrize(
    "extra",
    [
        '<Image name="hint" value="$hint"/>',
        '<Text name="note" value="$note"/>',
        '<Header value="$filename"/>',
    ],
)
def test_object_tags_without_a_control_do_not_count_as_data_keys(extra, tmp_path):
    config = (
        '<View><Image name="image" value="$image"/>'
        '<RectangleLabels name="box" toName="image"><Label value="Car"/></RectangleLabels>'
        f"{extra}</View>"
    )
    converter = _converter(config, tmp_path)
    assert converter._data_keys == ["image"]
    assert {"COCO", "VOC", "YOLO"} <= set(converter.supported_formats)
