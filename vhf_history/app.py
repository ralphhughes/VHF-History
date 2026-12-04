from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import sounddevice as sd
from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from vhf_history.recorder import (
    CHANNELS,
    AudioRecorder,
    RECORDING_NAME,
    delete_recording_file,
    list_recordings,
    storage_status,
)
from vhf_history.transcription import TranscriptionManager

BASE_DIR = Path(__file__).resolve().parent.parent
RECORDINGS_DIR = Path(
    os.environ.get("VHF_RECORDINGS_DIR", str(BASE_DIR / "recordings"))
).expanduser()
WEB_DIR = BASE_DIR / "web"
recorder = AudioRecorder(RECORDINGS_DIR)


@asynccontextmanager
async def lifespan(app: FastAPI):
    transcription = TranscriptionManager(
        RECORDINGS_DIR,
        BASE_DIR / "keywords.ini",
        BASE_DIR,
        model_name=os.environ.get("VHF_WHISPER_MODEL", "base.en"),
        timeout_seconds=float(os.environ.get("VHF_WHISPER_TIMEOUT", "600")),
    )
    transcription.recover_interrupted_jobs()
    app.state.transcription = transcription
    try:
        recorder.start()
    except Exception as exc:
        app.state.startup_error = str(exc)
    else:
        app.state.startup_error = None
    try:
        yield
    finally:
        transcription.shutdown()
        recorder.stop()


app = FastAPI(title="VHF History", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


class CaptureRequest(BaseModel):
    device_id: int | None = None


@app.get("/")
def home() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/status")
def get_status() -> dict[str, object]:
    status = recorder.status()
    status["startup_error"] = getattr(app.state, "startup_error", None)
    return status


@app.get("/api/channels")
def get_channels() -> list[str]:
    return list(CHANNELS)


@app.get("/api/devices")
def get_devices() -> list[dict[str, object]]:
    return [
        {"id": index, "name": device["name"], "channels": device["max_input_channels"]}
        for index, device in enumerate(sd.query_devices())
        if device["max_input_channels"] > 0
    ]


@app.post("/api/channel/{channel}")
def set_channel(channel: str) -> dict[str, str]:
    try:
        recorder.set_channel(channel)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"channel": recorder.get_channel()}


@app.post("/api/capture")
def restart_capture(request: CaptureRequest) -> dict[str, object]:
    try:
        recorder.start(request.device_id)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Audio capture failed: {exc}") from exc
    app.state.startup_error = None
    return recorder.status()


@app.delete("/api/capture")
def stop_capture() -> dict[str, object]:
    recorder.stop()
    return recorder.status()


@app.get("/api/recordings")
def get_recordings(
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = Query(default=26, ge=1, le=26),
) -> list[dict[str, object]]:
    if start is not None and start.tzinfo is None:
        raise HTTPException(status_code=400, detail="Start time must include a timezone")
    if end is not None and end.tzinfo is None:
        raise HTTPException(status_code=400, detail="End time must include a timezone")
    if start is not None and end is not None and start >= end:
        raise HTTPException(status_code=400, detail="Start time must precede end time")

    recordings = list_recordings(RECORDINGS_DIR, start=start, end=end, limit=limit)
    for recording in recordings:
        recording.update(app.state.transcription.list_status(str(recording["id"])))
    return recordings


@app.get("/api/storage")
def get_storage() -> dict[str, int]:
    return storage_status(RECORDINGS_DIR)


@app.get("/api/recordings/{recording_id}")
def get_recording(recording_id: str) -> FileResponse:
    if not RECORDING_NAME.fullmatch(recording_id):
        raise HTTPException(status_code=404, detail="Recording not found")
    path = RECORDINGS_DIR / recording_id
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Recording not found")
    return FileResponse(path, media_type="audio/wav", filename=recording_id)


@app.post("/api/recordings/{recording_id}/transcription", status_code=202)
def request_transcription(recording_id: str) -> dict[str, object]:
    try:
        return app.state.transcription.request(recording_id)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=404, detail="Recording not found") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/recordings/{recording_id}/transcription")
def get_transcription(recording_id: str) -> dict[str, object]:
    if (
        not RECORDING_NAME.fullmatch(recording_id)
        or not (RECORDINGS_DIR / recording_id).is_file()
    ):
        raise HTTPException(status_code=404, detail="Recording not found")
    transcription = app.state.transcription.get_state(recording_id)
    if transcription.get("status") != "completed":
        raise HTTPException(status_code=409, detail="Transcription is not complete")
    return transcription


@app.delete("/api/recordings/{recording_id}", status_code=204)
def delete_recording(recording_id: str) -> Response:
    if not delete_recording_file(RECORDINGS_DIR, recording_id):
        raise HTTPException(status_code=404, detail="Recording not found")
    return Response(status_code=204)
