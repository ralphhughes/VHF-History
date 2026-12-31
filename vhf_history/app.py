from __future__ import annotations

import hmac
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import sounddevice as sd
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import JSONResponse, RedirectResponse

from vhf_history.auth import AuthConfig, verify_password
from vhf_history.config import configured_channel_devices, load_project_env
from vhf_history.recorder import (
    AudioRecorder,
    RECORDING_NAME,
    delete_recording_file,
    list_recordings,
    storage_status,
)
from vhf_history.transcription import TranscriptionManager

BASE_DIR = Path(__file__).resolve().parent.parent
load_project_env(BASE_DIR)
RECORDINGS_DIR = Path(
    os.environ.get("VHF_RECORDINGS_DIR", str(BASE_DIR / "recordings"))
).expanduser()
WEB_DIR = BASE_DIR / "web"
try:
    auth_config = AuthConfig.from_environment(os.environ)
except ValueError:
    auth_config = None

channel_devices = configured_channel_devices()
recorders = {
    channel: AudioRecorder(RECORDINGS_DIR, channel)
    for channel in channel_devices
}


class LoginRequest(BaseModel):
    username: str
    password: str


class AuthenticationMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        public_paths = {"/login", "/api/login", "/api/logout"}
        if (
            request.url.path in public_paths
            or request.url.path.startswith("/static/")
        ):
            return await call_next(request)
        if request.session.get("authenticated"):
            return await call_next(request)
        if request.url.path.startswith("/api/"):
            return JSONResponse(
                {"detail": "Login required"},
                status_code=401,
            )
        return RedirectResponse("/login", status_code=303)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if auth_config is None:
        raise RuntimeError(
            "Authentication is not configured. Copy .env.example to .env "
            "and set VHF_USERNAME, VHF_PASSWORD_HASH, and VHF_SESSION_SECRET."
        )
    transcription = TranscriptionManager(
        RECORDINGS_DIR,
        BASE_DIR / "keywords.ini",
        BASE_DIR,
        model_name=os.environ.get("VHF_WHISPER_MODEL", "base.en"),
        timeout_seconds=float(os.environ.get("VHF_WHISPER_TIMEOUT", "600")),
    )
    transcription.recover_interrupted_jobs()
    app.state.transcription = transcription
    app.state.recorders = recorders
    try:
        for channel, recorder in recorders.items():
            recorder.start(channel_devices[channel])
    except Exception as exc:
        app.state.startup_error = str(exc)
    else:
        app.state.startup_error = None
    try:
        yield
    finally:
        transcription.shutdown()
        for recorder in recorders.values():
            recorder.stop()


app = FastAPI(title="VHF History", lifespan=lifespan)
app.add_middleware(AuthenticationMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=auth_config.session_secret if auth_config else "not-configured",
    session_cookie="vhf_session",
    max_age=60 * 60 * 24 * 30,
    same_site="lax",
)
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
@app.get("/")
def home() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/login")
def login_page() -> FileResponse:
    return FileResponse(WEB_DIR / "login.html")


@app.post("/api/login")
def login(request: LoginRequest, http_request: Request) -> dict[str, bool]:
    if auth_config is None or not hmac.compare_digest(
        request.username, auth_config.username
    ) or not verify_password(request.password, auth_config.password_hash):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    http_request.session.clear()
    http_request.session["authenticated"] = True
    return {"authenticated": True}


@app.post("/api/logout")
def logout(request: Request) -> dict[str, bool]:
    request.session.clear()
    return {"authenticated": False}


@app.get("/api/status")
def get_status() -> dict[str, object]:
    states = {
        channel: recorder.status()
        for channel, recorder in recorders.items()
    }
    return {
        "running": all(state["running"] for state in states.values()),
        "error": next(
            (state["error"] for state in states.values() if state["error"]),
            None,
        ),
        "dropped_frames": sum(
            int(state["dropped_frames"]) for state in states.values()
        ),
        "audio_stalled": any(state["audio_stalled"] for state in states.values()),
        "startup_error": getattr(app.state, "startup_error", None),
        "inputs": [
            {
                "channel": channel,
                "running": state["running"],
                "device_id": state["device_id"],
                "error": state["error"],
                "dropped_frames": state["dropped_frames"],
                "audio_stalled": state["audio_stalled"],
            }
            for channel, state in states.items()
        ],
    }


@app.get("/api/channels")
def get_channels() -> list[str]:
    return list(recorders)


@app.get("/api/devices")
def get_devices() -> list[dict[str, object]]:
    return [
        {"id": index, "name": device["name"], "channels": device["max_input_channels"]}
        for index, device in enumerate(sd.query_devices())
        if device["max_input_channels"] > 0
    ]


@app.post("/api/capture")
def restart_capture() -> dict[str, object]:
    try:
        for channel, recorder in recorders.items():
            recorder.start(channel_devices[channel])
    except Exception as exc:
        app.state.startup_error = str(exc)
        raise HTTPException(status_code=503, detail=f"Audio capture failed: {exc}") from exc
    app.state.startup_error = None
    return get_status()


@app.post("/api/capture/{channel}")
def restart_channel_capture(channel: str) -> dict[str, object]:
    recorder = recorders.get(channel)
    if recorder is None:
        raise HTTPException(status_code=404, detail="Channel input is not configured")
    try:
        recorder.start(channel_devices[channel])
    except Exception as exc:
        app.state.startup_error = None
        raise HTTPException(
            status_code=503,
            detail=f"Audio capture failed for channel {channel}: {exc}",
        ) from exc
    app.state.startup_error = None
    return get_status()


@app.delete("/api/capture")
def stop_capture() -> dict[str, object]:
    for recorder in recorders.values():
        recorder.stop()
    return get_status()


@app.delete("/api/capture/{channel}")
def stop_channel_capture(channel: str) -> dict[str, object]:
    recorder = recorders.get(channel)
    if recorder is None:
        raise HTTPException(status_code=404, detail="Channel input is not configured")
    recorder.stop()
    app.state.startup_error = None
    return get_status()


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
