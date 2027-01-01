"""The export transcript must match the exact prompt synthesized by the engine."""
import numpy as np
import pytest

from app.audio import RATE, write_wav
from app.domain import QuestionItem
from app.exporter import export_project
from app.limits import make_prompt


@pytest.mark.parametrize("intro", ["You should say:", "YOU SHOULD SAY:", "you should say："])
def test_existing_cue_introduction_is_not_duplicated_or_rejected(tmp_path, intro):
    item = QuestionItem(id="one", question="Describe a journey. " + intro,
                        cues=["Where you went", "Why you enjoyed it"],
                        answer="I enjoyed a journey to a peaceful lake.")
    prompt = make_prompt(item)
    tone = (.1 * np.sin(np.arange(RATE) * (2 * np.pi * 220 / RATE))).astype(np.float32)
    path = tmp_path / "source.wav"
    write_wav(path, np.concatenate([tone, np.zeros(RATE, np.float32), tone]))
    record = {"id": item.id, "question": item.question, "cues": item.cues, "answer": item.answer,
              "track_path": str(path), "question_frames": RATE, "answer_frames": RATE,
              "duration_frames": RATE * 3,
              "segments": [{"kind": "question", "text": prompt, "start_frame": 0, "end_frame": RATE},
                           {"kind": "answer", "text": item.answer, "start_frame": RATE * 2,
                            "end_frame": RATE * 3}]}
    output = tmp_path / "export"
    result = export_project(output, "Journey", [record])
    transcript = (output / result["txt"]).read_text(encoding="utf-8")
    lyrics = (output / result["lrc"]).read_text(encoding="utf-8")
    assert transcript.lower().count("you should say") == 1
    assert lyrics.lower().count("you should say") == 1
    assert all(cue in transcript and cue in lyrics for cue in item.cues)
