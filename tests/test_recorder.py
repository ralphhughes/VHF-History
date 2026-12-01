from array import array
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import wave

from vhf_history.recorder import (
    CAPTURE_SAMPLE_RATE,
    FRAME_BYTES,
    SpeechSegmenter,
    delete_recording_file,
    list_recordings,
    storage_status,
    waveform_peaks,
)


class MarkerDetector:
    def is_speech(self, frame: bytes, sample_rate: int) -> bool:
        assert sample_rate == CAPTURE_SAMPLE_RATE
        return frame[0] == 1


def frame(marker: int = 0) -> bytes:
    return bytes([marker]) + bytes(FRAME_BYTES - 1)


def test_silence_is_not_saved_and_speech_keeps_short_context() -> None:
    saved: list[tuple[datetime, str, bytes]] = []
    segmenter = SpeechSegmenter(
        MarkerDetector(),
        lambda started_at, channel, audio: saved.append((started_at, channel, audio)),
        lambda: "16",
        pre_roll_ms=150,
        trailing_silence_ms=60,
    )

    segmenter.process(frame())
    for _ in range(8):
        segmenter.process(frame(1))
    for _ in range(2):
        segmenter.process(frame())

    assert len(saved) == 1
    started_at, channel, audio = saved[0]
    assert started_at.tzinfo is not None
    assert channel == "16"
    assert len(audio) == FRAME_BYTES * 11


def test_short_click_is_not_saved() -> None:
    saved: list[tuple[datetime, str, bytes]] = []
    segmenter = SpeechSegmenter(
        MarkerDetector(),
        lambda started_at, channel, audio: saved.append((started_at, channel, audio)),
        lambda: "16",
    )

    for _ in range(2):
        segmenter.process(frame(1))
    for _ in range(50):
        segmenter.process(frame())

    assert saved == []


def test_default_trailing_silence_keeps_brief_pauses_in_one_segment() -> None:
    saved: list[tuple[datetime, str, bytes]] = []
    segmenter = SpeechSegmenter(
        MarkerDetector(),
        lambda started_at, channel, audio: saved.append((started_at, channel, audio)),
        lambda: "16",
    )

    for _ in range(5):
        segmenter.process(frame(1))
    for _ in range(49):
        segmenter.process(frame())
    assert saved == []

    for _ in range(5):
        segmenter.process(frame(1))
    for _ in range(50):
        segmenter.process(frame())

    assert len(saved) == 1
    assert len(saved[0][2]) == FRAME_BYTES * 109


def test_channel_is_fixed_when_speech_starts() -> None:
    saved: list[tuple[datetime, str, bytes]] = []
    channel = ["0"]
    segmenter = SpeechSegmenter(
        MarkerDetector(),
        lambda started_at, recorded_channel, audio: saved.append(
            (started_at, recorded_channel, audio)
        ),
        lambda: channel[0],
        trailing_silence_ms=30,
    )

    for _ in range(8):
        segmenter.process(frame(1))
    channel[0] = "31"
    segmenter.process(frame())

    assert saved[0][1] == "0"


def test_long_speech_is_split_into_bounded_segments() -> None:
    saved: list[tuple[datetime, str, bytes]] = []
    segmenter = SpeechSegmenter(
        MarkerDetector(),
        lambda started_at, channel, audio: saved.append((started_at, channel, audio)),
        lambda: "31",
        max_segment_ms=300,
    )

    for _ in range(20):
        segmenter.process(frame(1))

    assert len(saved) == 2
    assert all(len(segment[2]) == FRAME_BYTES * 10 for segment in saved)


def test_waveform_peaks_are_normalized_per_bucket() -> None:
    samples = array("h", [0, -32768, 0, 16384, -8192, 0])

    assert waveform_peaks(samples.tobytes(), point_count=3) == [100, 50, 25]


def test_recording_listing_includes_cached_waveform_and_duration() -> None:
    with TemporaryDirectory() as directory:
        recordings_dir = Path(directory)
        path = recordings_dir / "20261127T123456000000Z_ch16_1234abcd.wav"
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16_000)
            output.writeframes(array("h", [0] * 16_000).tobytes())

        recording = list_recordings(recordings_dir)[0]
        assert recording["duration_seconds"] == 1.0
        assert recording["waveform"] == [0] * 64


def test_recording_listing_filters_date_range_and_limits_waveform_work() -> None:
    with TemporaryDirectory() as directory:
        recordings_dir = Path(directory)
        recording_ids = [
            "20261127T115959000000Z_ch16_aaaa0001.wav",
            "20261127T120000000000Z_ch16_aaaa0002.wav",
            "20261127T125959000000Z_ch16_aaaa0003.wav",
            "20261127T130000000000Z_ch16_aaaa0004.wav",
        ]
        for recording_id in recording_ids:
            path = recordings_dir / recording_id
            with wave.open(str(path), "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(16_000)
                output.writeframes(array("h", [0] * 16).tobytes())

        recordings = list_recordings(
            recordings_dir,
            start=datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc),
            end=datetime(2026, 11, 27, 13, 0, tzinfo=timezone.utc),
            limit=1,
        )

        assert [recording["id"] for recording in recordings] == [recording_ids[2]]


def test_recording_listing_keeps_unreadable_wav_visible_for_deletion() -> None:
    with TemporaryDirectory() as directory:
        recordings_dir = Path(directory)
        recording_id = "20261127T123456000000Z_ch16_1234abcd.wav"
        (recordings_dir / recording_id).write_bytes(b"")

        recording = list_recordings(recordings_dir)[0]

        assert recording["id"] == recording_id
        assert recording["duration_seconds"] is None
        assert recording["waveform"] == []
        assert recording["waveform_error"] == "Unreadable WAV (EOFError)"


def test_storage_status_counts_recordings_and_reports_partition_space() -> None:
    with TemporaryDirectory() as directory:
        recordings_dir = Path(directory)
        recording = recordings_dir / "20261127T123456000000Z_ch16_1234abcd.wav"
        recording.write_bytes(b"recording-data")
        (recordings_dir / "unmanaged.wav").write_bytes(b"not-a-recording")

        status = storage_status(recordings_dir)

        assert status["recordings_bytes"] == len(b"recording-data")
        assert status["disk_total_bytes"] > 0
        assert 0 <= status["disk_free_bytes"] <= status["disk_total_bytes"]


def test_delete_recording_rejects_invalid_paths_and_removes_valid_clip() -> None:
    with TemporaryDirectory() as directory:
        recordings_dir = Path(directory)
        recording_id = "20261127T123456000000Z_ch16_1234abcd.wav"
        recording = recordings_dir / recording_id
        recording.write_bytes(b"recording")
        transcription = recording.with_suffix(".transcription.json")
        transcription.write_text("{}", encoding="utf-8")

        assert not delete_recording_file(recordings_dir, "../outside.wav")
        assert recording.exists()
        assert transcription.exists()
        assert delete_recording_file(recordings_dir, recording_id)
        assert not recording.exists()
        assert not transcription.exists()
        assert not delete_recording_file(recordings_dir, recording_id)
