from pathlib import Path
from tempfile import TemporaryDirectory

from vhf_history.transcription import (
    TranscriptionManager,
    detect_phrases,
    load_keywords,
)


def test_keyword_matching_ignores_accents_case_and_punctuation() -> None:
    phrases = [
        "Securité",
        "Pan-pan",
        "Mayday",
        "Holyhead Coastguard",
        "Llandudno Lifeboat",
    ]

    assert detect_phrases(
        "SECURITE, PAN PAN! MAY DAY from Holyhead Coast Guard, Llandudno life boat.",
        phrases,
    ) == phrases
    assert detect_phrases("A pan is on the table.", phrases) == []


def test_transcription_is_requested_manually_and_saved_with_detected_phrases() -> None:
    with TemporaryDirectory() as directory:
        recordings_dir = Path(directory)
        recording_id = "20261127T123456000000Z_ch16_1234abcd.wav"
        (recordings_dir / recording_id).write_bytes(b"audio")
        keywords_path = recordings_dir / "keywords.ini"
        keywords_path.write_text(
            "# Phrases\nHolyhead Coastguard\nSecurité\nHolyhead Coastguard\n",
            encoding="utf-8",
        )
        calls: list[tuple[Path, str]] = []

        def transcriber(audio_path: Path, model_name: str) -> str:
            calls.append((audio_path, model_name))
            return "Holyhead Coastguard, securite."

        manager = TranscriptionManager(
            recordings_dir,
            keywords_path,
            recordings_dir,
            transcriber=transcriber,
        )
        try:
            assert calls == []
            assert manager.get_state(recording_id)["status"] == "not_started"
            queued = manager.request(recording_id)
            assert queued["status"] == "queued"
        finally:
            manager.shutdown(wait=True)

        assert calls == [(recordings_dir / recording_id, "base.en")]
        state = manager.get_state(recording_id)
        assert state["status"] == "completed"
        assert state["text"] == "Holyhead Coastguard, securite."
        assert state["detected_phrases"] == ["Holyhead Coastguard", "Securité"]
        assert load_keywords(keywords_path) == ["Holyhead Coastguard", "Securité"]


def test_completed_transcription_recomputes_outdated_phrase_tags() -> None:
    with TemporaryDirectory() as directory:
        recordings_dir = Path(directory)
        recording_id = "20261127T123456000000Z_ch16_1234abcd.wav"
        (recordings_dir / recording_id).write_bytes(b"audio")
        keywords_path = recordings_dir / "keywords.ini"
        keywords_path.write_text("Holyhead Coastguard\n", encoding="utf-8")
        metadata_path = (recordings_dir / recording_id).with_suffix(
            ".transcription.json"
        )
        metadata_path.write_text(
            '{"status":"completed","text":"Holyhead Coast Guard"}',
            encoding="utf-8",
        )
        manager = TranscriptionManager(
            recordings_dir,
            keywords_path,
            recordings_dir,
        )
        try:
            state = manager.get_state(recording_id)
        finally:
            manager.shutdown()

        assert state["detected_phrases"] == ["Holyhead Coastguard"]
        assert state["phrase_match_version"] == 1


def test_transcription_failure_is_persisted_for_manual_retry() -> None:
    with TemporaryDirectory() as directory:
        recordings_dir = Path(directory)
        recording_id = "20261127T123456000000Z_ch16_1234abcd.wav"
        (recordings_dir / recording_id).write_bytes(b"audio")
        keywords_path = recordings_dir / "keywords.ini"
        keywords_path.write_text("Mayday\n", encoding="utf-8")

        def fail_transcriber(audio_path: Path, model_name: str) -> str:
            raise RuntimeError("model unavailable")

        manager = TranscriptionManager(
            recordings_dir,
            keywords_path,
            recordings_dir,
            transcriber=fail_transcriber,
        )
        try:
            manager.request(recording_id)
        finally:
            manager.shutdown(wait=True)

        state = manager.get_state(recording_id)
        assert state["status"] == "failed"
        assert "model unavailable" in state["error"]
