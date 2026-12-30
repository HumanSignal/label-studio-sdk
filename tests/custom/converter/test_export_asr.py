import json
import wave
from pathlib import Path

import pytest

from label_studio_sdk.converter import Converter


@pytest.mark.parametrize("transcripts", [[None, ["two"]], [["one"], None, ["three"]], [[], ["two"]], [[""]]])
def test_asr_manifest_skips_tasks_without_transcripts(tmp_path, transcripts):
    config = """
    <View>
      <Audio name="audio" value="$audio"/>
      <TextArea name="transcript" toName="audio"/>
    </View>
    """
    tasks = []
    for index, transcript in enumerate(transcripts):
        filename = f"{index}.wav"
        with wave.open(str(tmp_path / filename), "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            audio.writeframes(bytes(160))

        annotations = []
        if transcript is not None:
            value = {"text": transcript}
            annotations = [{"result": [{"from_name": "transcript", "value": value}]}]
        tasks.append({"id": index, "data": {"audio": f"/data/upload/{filename}"}, "annotations": annotations})

    source = tmp_path / "tasks.json"
    source.write_text(json.dumps(tasks))
    output = tmp_path / "export"
    converter = Converter(config, project_dir=str(tmp_path), upload_dir=str(tmp_path))
    converter.convert(str(source), str(output), "ASR_MANIFEST", is_dir=False)

    rows = [json.loads(line) for line in (output / "manifest.json").read_text().splitlines()]
    assert [(Path(row["audio_filepath"]).name, row["text"]) for row in rows] == [
        (f"{i}.wav", text[0]) for i, text in enumerate(transcripts) if text
    ]
