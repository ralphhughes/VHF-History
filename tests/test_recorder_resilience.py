import sys
import threading
import time
import types
import wave
from array import array
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from vhf_history import recorder as recorder_module
from vhf_history.recorder import (
    FRAME_BYTES,
    AudioRecorder,
    delete_recording_file,
    list_recordings,
)


class FakeStream:
    instances: list["FakeStream"] = []

    def __init__(self, **kwargs) -> None:
        self.callback = kwargs["callback"]
        self.closed = False
        FakeStream.instances.append(self)

    def start(self) -> None:
        time.sleep(0.01)  # widen the window for overlapping start() calls

    def stop(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class FakeVad:
    def __init__(self, mode: int) -> None:
        pass

    def is_speech(self, frame: bytes, sample_rate: int) -> bool:
        return frame[:2] != b"\x00\x00"


def install_fake_audio(monkeypatch) -> None:
    FakeStream.instances = []
    monkeypatch.setitem(
        sys.modules, "sounddevice", types.SimpleNamespace(InputStream=FakeStream)
    )
    monkeypatch.setitem(sys.modules, "webrtcvad", types.SimpleNamespace(Vad=FakeVad))


def feed_clip(stream: FakeStream) -> None:
    speech = np.full((FRAME_BYTES // 2, 1), 500, dtype=np.int16)
    silence = np.zeros((FRAME_BYTES // 2, 1), dtype=np.int16)
    for block, count in ((speech, 15), (silence, 60)):
        for _ in range(count):
            stream.callback(block, len(block), None, None)
            time.sleep(0.001)


def wait_until(condition, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert condition()


def write_wav(path: Path) -> None:
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(array("h", [0] * 16).tobytes())


def test_failed_save_is_reported_but_capture_continues(monkeypatch) -> None:
    install_fake_audio(monkeypatch)
    with TemporaryDirectory() as directory:
        recorder = AudioRecorder(Path(directory))
        real_save = recorder._save_segment
        attempts: list[tuple] = []

        def flaky_save(*args) -> None:
            attempts.append(args)
            if len(attempts) == 1:
                raise OSError(28, "No space left on device")
            real_save(*args)

        recorder._save_segment = flaky_save
        recorder.start()
        try:
            feed_clip(FakeStream.instances[0])
            wait_until(lambda: len(attempts) == 1)
            feed_clip(FakeStream.instances[0])
            wait_until(lambda: len(list(Path(directory).glob("*.wav"))) == 1)

            status = recorder.status()
            assert status["running"] is True
            assert "No space left" in status["error"]
        finally:
            recorder.stop()


def test_status_reports_stalled_audio_input(monkeypatch) -> None:
    install_fake_audio(monkeypatch)
    with TemporaryDirectory() as directory:
        recorder = AudioRecorder(Path(directory))
        assert recorder.status()["audio_stalled"] is False
        recorder.start()
        try:
            assert recorder.status()["audio_stalled"] is False
            recorder._last_audio_at = (
                time.monotonic() - recorder_module.AUDIO_STALL_SECONDS - 1
            )
            assert recorder.status()["audio_stalled"] is True

            FakeStream.instances[0].callback(
                np.zeros((FRAME_BYTES // 2, 1), dtype=np.int16), 1, None, None
            )
            assert recorder.status()["audio_stalled"] is False
        finally:
            recorder.stop()
        assert recorder.status()["audio_stalled"] is False


def test_overlapping_starts_leave_exactly_one_open_stream(monkeypatch) -> None:
    install_fake_audio(monkeypatch)
    with TemporaryDirectory() as directory:
        recorder = AudioRecorder(Path(directory))
        threads = [threading.Thread(target=recorder.start) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        try:
            assert [s.closed for s in FakeStream.instances].count(False) == 1
        finally:
            recorder.stop()
        assert all(stream.closed for stream in FakeStream.instances)


def test_concurrent_listing_and_deleting_does_not_fail() -> None:
    with TemporaryDirectory() as directory:
        recordings_dir = Path(directory)
        ids = [f"20261127T1200{n:02d}000000Z_ch16_aaaa{n:04d}.wav" for n in range(20)]
        for recording_id in ids:
            write_wav(recordings_dir / recording_id)
        errors: list[BaseException] = []

        def list_repeatedly() -> None:
            try:
                for _ in range(50):
                    list_recordings(recordings_dir)
            except BaseException as exc:  # noqa: BLE001 - report any failure
                errors.append(exc)

        threads = [threading.Thread(target=list_repeatedly) for _ in range(4)]
        for thread in threads:
            thread.start()
        for recording_id in ids:
            try:
                delete_recording_file(recordings_dir, recording_id)
            except PermissionError:
                pass  # Windows refuses to delete a WAV a lister has open; Linux doesn't
        for thread in threads:
            thread.join()

        assert errors == []


def test_waveform_cache_is_bounded(monkeypatch) -> None:
    monkeypatch.setattr(recorder_module, "WAVEFORM_CACHE_LIMIT", 3)
    recorder_module._waveform_cache.clear()
    with TemporaryDirectory() as directory:
        recordings_dir = Path(directory)
        for n in range(6):
            write_wav(
                recordings_dir / f"20261127T1200{n:02d}000000Z_ch16_aaaa{n:04d}.wav"
            )

        assert len(list_recordings(recordings_dir, limit=6)) == 6

    assert len(recorder_module._waveform_cache) == 3
    recorder_module._waveform_cache.clear()
