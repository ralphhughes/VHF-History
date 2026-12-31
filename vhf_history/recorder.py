from __future__ import annotations

import logging
import queue
import re
import shutil
import sys
import threading
import time
import wave
from array import array
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Protocol
from uuid import uuid4

CHANNELS = ("0", "16", "31")
CAPTURE_SAMPLE_RATE = 48_000
RECORDING_SAMPLE_RATE = 16_000
FRAME_MS = 30
FRAME_BYTES = CAPTURE_SAMPLE_RATE * FRAME_MS // 1000 * 2
SPEECH_TRIGGER_WINDOW_FRAMES = 5
SPEECH_TRIGGER_FRAMES = 3
MIN_SPEECH_FRAMES = 8
RECORDING_NAME = re.compile(
    r"(?P<timestamp>\d{8}T\d{12}Z)_ch(?P<channel>0|16|31)_(?P<id>[0-9a-f]{8})\.wav"
)
WAVEFORM_POINTS = 64
WAVEFORM_CACHE_LIMIT = 512
# No audio callback for this long means the input device has stalled or vanished.
AUDIO_STALL_SECONDS = 10.0
# Request threads share this cache, so every access must hold the lock.
_waveform_cache: dict[
    Path, tuple[int, int, float | None, list[int], str | None]
] = {}
_waveform_cache_lock = threading.Lock()
LOGGER = logging.getLogger(__name__)


class VoiceDetector(Protocol):
    def is_speech(self, frame: bytes, sample_rate: int) -> bool: ...


class SpeechSegmenter:
    def __init__(
        self,
        detector: VoiceDetector,
        on_segment: Callable[[datetime, str, bytes], None],
        channel: Callable[[], str],
        *,
        sample_rate: int = CAPTURE_SAMPLE_RATE,
        frame_ms: int = FRAME_MS,
        pre_roll_ms: int = 300,
        trailing_silence_ms: int = 1500,
        max_segment_ms: int = 120_000,
    ) -> None:
        self.detector = detector
        self.on_segment = on_segment
        self.channel = channel
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.pre_roll: deque[tuple[bytes, bool]] = deque(
            maxlen=max(1, pre_roll_ms // frame_ms)
        )
        self.speech_history: deque[bool] = deque(
            maxlen=SPEECH_TRIGGER_WINDOW_FRAMES
        )
        self.trailing_silence_frames = max(1, trailing_silence_ms // frame_ms)
        self.max_segment_frames = max(1, max_segment_ms // frame_ms)
        self.active_frames: list[bytes] = []
        self.speech_frames = 0
        self.silence_frames = 0
        self.started_at: datetime | None = None
        self.active_channel: str | None = None

    def process(self, frame: bytes) -> None:
        if len(frame) != self.sample_rate * self.frame_ms // 1000 * 2:
            raise ValueError("Audio frame has an unexpected length")

        voiced = self.detector.is_speech(frame, self.sample_rate)
        if not self.active_frames:
            self.pre_roll.append((frame, voiced))
            self.speech_history.append(voiced)
            if sum(self.speech_history) < SPEECH_TRIGGER_FRAMES:
                return
            now = datetime.now(timezone.utc)
            self.started_at = now - timedelta(
                milliseconds=(len(self.pre_roll) - 1) * self.frame_ms
            )
            self.active_channel = self.channel()
            self.active_frames = [buffered_frame for buffered_frame, _ in self.pre_roll]
            self.speech_frames = sum(
                buffered_voiced for _, buffered_voiced in self.pre_roll
            )
            self.pre_roll.clear()
            self.silence_frames = 0
            return

        self.active_frames.append(frame)
        if voiced:
            self.speech_frames += 1
        if len(self.active_frames) >= self.max_segment_frames:
            self.flush()
            return
        if voiced:
            self.silence_frames = 0
            return

        self.silence_frames += 1
        if self.silence_frames >= self.trailing_silence_frames:
            self.flush()

    def flush(self) -> None:
        if (
            self.speech_frames >= MIN_SPEECH_FRAMES
            and self.started_at
            and self.active_channel
        ):
            self.on_segment(
                self.started_at, self.active_channel, b"".join(self.active_frames)
            )
        self.active_frames.clear()
        self.pre_roll.clear()
        self.speech_history.clear()
        self.speech_frames = 0
        self.silence_frames = 0
        self.started_at = None
        self.active_channel = None


class AudioRecorder:
    def __init__(self, recordings_dir: Path, channel: str = "16") -> None:
        if channel not in CHANNELS:
            raise ValueError(f"Unsupported channel: {channel}")
        self.recordings_dir = recordings_dir
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        self._channel = channel
        self._channel_lock = threading.Lock()
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=200)
        self._stop_event = threading.Event()
        self._stream = None
        self._worker: threading.Thread | None = None
        self._running = False
        self._error: str | None = None
        self._device_id: int | None = None
        self._dropped_frames = 0
        self._last_audio_at: float | None = None
        self._state_lock = threading.Lock()
        # Serialises start()/stop() so overlapping requests cannot leak streams or workers.
        self._control_lock = threading.RLock()

    def set_channel(self, channel: str) -> None:
        if channel not in CHANNELS:
            raise ValueError(f"Unsupported channel: {channel}")
        with self._channel_lock:
            self._channel = channel

    def get_channel(self) -> str:
        with self._channel_lock:
            return self._channel

    def status(self) -> dict[str, object]:
        with self._state_lock:
            stalled = (
                self._running
                and self._last_audio_at is not None
                and time.monotonic() - self._last_audio_at > AUDIO_STALL_SECONDS
            )
            return {
                "running": self._running,
                "error": self._error,
                "device_id": self._device_id,
                "dropped_frames": self._dropped_frames,
                "audio_stalled": stalled,
                "channel": self.get_channel(),
            }

    def start(self, device_id: int | None = None) -> None:
        with self._control_lock:
            self._start_locked(device_id)

    def _start_locked(self, device_id: int | None) -> None:
        self.stop()
        import sounddevice as sd
        import webrtcvad

        self._stop_event.clear()
        self._queue = queue.Queue(maxsize=200)
        detector = webrtcvad.Vad(3)
        segmenter = SpeechSegmenter(detector, self._store_segment, self.get_channel)

        def process_audio() -> None:
            pending = bytearray()
            try:
                while not self._stop_event.is_set() or not self._queue.empty():
                    try:
                        chunk = self._queue.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if chunk is None:
                        continue
                    pending.extend(chunk)
                    while len(pending) >= FRAME_BYTES:
                        frame = bytes(pending[:FRAME_BYTES])
                        del pending[:FRAME_BYTES]
                        segmenter.process(frame)
                segmenter.flush()
            except Exception as exc:
                self._stop_event.set()
                with self._state_lock:
                    self._error = f"Audio processing failed: {exc}"
                    self._running = False

        def audio_callback(indata, frames, time_info, status) -> None:
            if self._stop_event.is_set():
                return
            with self._state_lock:
                self._last_audio_at = time.monotonic()
                if status:
                    self._error = str(status)
            try:
                self._queue.put_nowait(bytes(indata))
            except queue.Full:
                with self._state_lock:
                    self._dropped_frames += 1

        with self._state_lock:
            self._last_audio_at = time.monotonic()
        self._worker = threading.Thread(target=process_audio, daemon=True)
        self._worker.start()
        try:
            self._stream = sd.InputStream(
                samplerate=CAPTURE_SAMPLE_RATE,
                channels=1,
                dtype="int16",
                blocksize=FRAME_BYTES // 2,
                device=device_id,
                callback=audio_callback,
            )
            self._stream.start()
        except Exception as exc:
            self._stop_event.set()
            self._worker.join()
            self._worker = None
            stream = self._stream
            self._stream = None
            if stream is not None:
                try:
                    stream.close()
                except Exception as close_error:
                    exc.add_note(f"Could not close the failed audio stream: {close_error}")
            with self._state_lock:
                self._running = False
                self._error = str(exc)
            raise

        with self._state_lock:
            self._running = True
            self._error = None
            self._device_id = device_id
            self._dropped_frames = 0

    def stop(self) -> None:
        with self._control_lock:
            stream = self._stream
            self._stream = None
            if stream is not None:
                stream.stop()
                stream.close()
            worker = self._worker
            if worker is not None:
                self._stop_event.set()
                worker.join()
                self._worker = None
            with self._state_lock:
                self._running = False

    def _store_segment(self, started_at: datetime, channel: str, pcm: bytes) -> None:
        # A failed save (full disk, I/O error) loses that clip but must not end capture.
        try:
            self._save_segment(started_at, channel, pcm)
        except Exception as exc:
            LOGGER.exception("Could not save recording")
            with self._state_lock:
                self._error = f"Could not save recording: {exc}"

    def _save_segment(self, started_at: datetime, channel: str, pcm: bytes) -> None:
        import numpy as np

        samples = np.frombuffer(pcm, dtype=np.int16)
        if samples.size % 3:
            raise ValueError(
                "Captured audio length is not divisible by the resampling ratio"
            )
        # A three-sample box filter keeps VHF speech in band while reducing 48 kHz to 16 kHz.
        samples_16k = (
            samples.reshape(-1, 3).astype(np.int32).sum(axis=1) // 3
        ).astype(np.int16)
        timestamp = started_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        filename = f"{timestamp}_ch{channel}_{uuid4().hex[:8]}.wav"
        path = self.recordings_dir / filename
        temporary_path = path.with_suffix(".wav.tmp")
        with wave.open(str(temporary_path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(RECORDING_SAMPLE_RATE)
            output.writeframes(samples_16k.tobytes())
        temporary_path.replace(path)


def waveform_peaks(pcm: bytes, point_count: int = WAVEFORM_POINTS) -> list[int]:
    if point_count < 1:
        raise ValueError("Waveform point count must be positive")
    if len(pcm) % 2:
        raise ValueError("16-bit PCM data must have an even byte length")

    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    if not samples:
        return []

    bucket_count = min(point_count, len(samples))
    peaks = []
    for index in range(bucket_count):
        start = index * len(samples) // bucket_count
        end = (index + 1) * len(samples) // bucket_count
        peak = max(abs(samples[sample]) for sample in range(start, end))
        peaks.append(round(peak * 100 / 32768))
    return peaks


def delete_recording_file(recordings_dir: Path, recording_id: str) -> bool:
    if not RECORDING_NAME.fullmatch(recording_id):
        return False
    path = recordings_dir / recording_id
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    try:
        path.with_suffix(".transcription.json").unlink()
    except FileNotFoundError:
        pass
    with _waveform_cache_lock:
        _waveform_cache.pop(path, None)
    return True


def list_recordings(
    recordings_dir: Path,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = 26,
) -> list[dict[str, object]]:
    if limit < 1:
        raise ValueError("Recording list limit must be positive")
    if start is not None and start.tzinfo is None:
        raise ValueError("Recording list start must include a timezone")
    if end is not None and end.tzinfo is None:
        raise ValueError("Recording list end must include a timezone")
    start_utc = start.astimezone(timezone.utc) if start is not None else None
    end_utc = end.astimezone(timezone.utc) if end is not None else None
    if start_utc is not None and end_utc is not None and start_utc >= end_utc:
        raise ValueError("Recording list start must precede end")

    recordings = []
    for path in sorted(
        recordings_dir.glob("*.wav"),
        key=lambda candidate: candidate.name,
        reverse=True,
    ):
        match = RECORDING_NAME.fullmatch(path.name)
        if match is None:
            continue
        started = datetime.strptime(
            match.group("timestamp"), "%Y%m%dT%H%M%S%fZ"
        ).replace(tzinfo=timezone.utc)
        if start_utc is not None and started < start_utc:
            break
        if end_utc is not None and started >= end_utc:
            continue
        try:
            metadata = path.stat()
        except FileNotFoundError:
            continue
        if not path.is_file():
            continue

        with _waveform_cache_lock:
            cached = _waveform_cache.get(path)
        if cached and (cached[0], cached[1]) == (metadata.st_mtime_ns, metadata.st_size):
            duration, peaks, waveform_error = cached[2], cached[3], cached[4]
        else:
            try:
                with wave.open(str(path), "rb") as audio:
                    frame_count = audio.getnframes()
                    frame_rate = audio.getframerate()
                    if (
                        audio.getnchannels() != 1
                        or audio.getsampwidth() != 2
                        or frame_rate <= 0
                    ):
                        raise wave.Error("Unexpected WAV format")
                    duration = round(frame_count / frame_rate, 1)
                    peaks = waveform_peaks(audio.readframes(frame_count))
            except FileNotFoundError:
                continue
            except (EOFError, wave.Error, OSError, ValueError) as exc:
                duration = None
                peaks = []
                waveform_error = type(exc).__name__
                LOGGER.warning("Unreadable recording %s: %s", path.name, waveform_error)
            else:
                waveform_error = None
            with _waveform_cache_lock:
                _waveform_cache[path] = (
                    metadata.st_mtime_ns,
                    metadata.st_size,
                    duration,
                    peaks,
                    waveform_error,
                )
                while len(_waveform_cache) > WAVEFORM_CACHE_LIMIT:
                    del _waveform_cache[next(iter(_waveform_cache))]

        recording: dict[str, object] = {
            "id": path.name,
            "started_at": started.isoformat(),
            "channel": match.group("channel"),
            "duration_seconds": duration,
            "waveform": peaks,
        }
        if waveform_error is not None:
            recording["waveform_error"] = f"Unreadable WAV ({waveform_error})"
        recordings.append(recording)
        if len(recordings) >= limit:
            break

    return recordings


def storage_status(recordings_dir: Path) -> dict[str, int]:
    recordings_bytes = 0
    for path in recordings_dir.glob("*.wav"):
        if RECORDING_NAME.fullmatch(path.name) is None:
            continue
        try:
            recordings_bytes += path.stat().st_size
        except FileNotFoundError:
            continue

    usage = shutil.disk_usage(recordings_dir)
    return {
        "recordings_bytes": recordings_bytes,
        "disk_total_bytes": usage.total,
        "disk_free_bytes": usage.free,
    }
