import subprocess
import sys
import types
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from vhf_history import transcription
from vhf_history.transcription import (
    TranscriptionManager,
    build_prompt,
    detect_phrases,
)


def test_keyword_matching_accepts_spoken_numbers_and_spelled_initials() -> None:
    phrases = ["Channel Zero", "Conwy ILB", "Channel 31", "Channel 16"]

    assert detect_phrases("switch to channel 0 now", phrases) == ["Channel Zero"]
    assert detect_phrases("Channel zero.", phrases) == ["Channel Zero"]
    assert detect_phrases("Conwy I.L.B. launching", phrases) == ["Conwy ILB"]
    assert detect_phrases("Conwy I L B launching", phrases) == ["Conwy ILB"]
    assert detect_phrases("channel thirty-one", phrases) == ["Channel 31"]
    assert detect_phrases("channel sixteen", phrases) == ["Channel 16"]
    assert detect_phrases("channel 160", phrases) == []


def test_whisper_receives_vad_filter_and_keyword_prompt(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class FakeModel:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def transcribe(self, audio, **kwargs):
            captured.update(kwargs)
            return [types.SimpleNamespace(text=" Mayday ")], None

    monkeypatch.setitem(
        sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=FakeModel)
    )
    with TemporaryDirectory() as directory:
        keywords = Path(directory) / "keywords.ini"
        keywords.write_text("Mayday\nHolyhead Coastguard\n", encoding="utf-8")

        text = transcription._transcribe_file(Path("clip.wav"), "base.en", keywords)

    assert text == "Mayday"
    assert captured["vad_filter"] is True
    assert captured["condition_on_previous_text"] is False
    assert "Mayday, Holyhead Coastguard" in captured["initial_prompt"]


def test_prompt_is_length_limited() -> None:
    assert len(build_prompt(["word"] * 1000)) <= transcription.PROMPT_MAX_CHARS


def test_hung_whisper_is_stopped_and_reported(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(command, **kwargs):
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(transcription.subprocess, "run", fake_run)
    with TemporaryDirectory() as directory:
        path = Path(directory)
        manager = TranscriptionManager(
            path, path / "keywords.ini", path, timeout_seconds=7
        )
        try:
            with pytest.raises(RuntimeError, match="7 seconds"):
                manager._run_whisper_subprocess(path / "clip.wav", "base.en")
        finally:
            manager.shutdown()

    assert seen["timeout"] == 7


def test_whisper_output_is_read_from_last_stdout_line(monkeypatch) -> None:
    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(
            command, 0, stdout='download progress...\n{"text": "Mayday"}\n', stderr=""
        )

    monkeypatch.setattr(transcription.subprocess, "run", fake_run)
    with TemporaryDirectory() as directory:
        path = Path(directory)
        manager = TranscriptionManager(path, path / "keywords.ini", path)
        try:
            assert (
                manager._run_whisper_subprocess(path / "clip.wav", "base.en")
                == "Mayday"
            )
        finally:
            manager.shutdown()
