from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import threading
import unicodedata
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from vhf_history.recorder import RECORDING_NAME

LOGGER = logging.getLogger(__name__)
TRANSCRIPTION_SUFFIX = ".transcription.json"
# Bump when normalisation changes so saved transcripts are re-matched on next read.
PHRASE_MATCH_VERSION = 2
DEFAULT_TIMEOUT_SECONDS = 600.0
PROMPT_PREFIX = "UK maritime VHF radio traffic. "
PROMPT_MAX_CHARS = 800
_NON_WORD = re.compile(r"[^\w]+", re.UNICODE)
_WORD_PAIR_ALIASES = {
    ("coast", "guard"): "coastguard",
    ("life", "boat"): "lifeboat",
    ("may", "day"): "mayday",
    ("pan", "pan"): "panpan",
    ("thirty", "one"): "31",
}
# Whisper may write channel numbers as digits or words; compare them as digits.
_NUMBER_ALIASES = {"zero": "0", "sixteen": "16"}


def _merge_spelled_letters(tokens: list[str]) -> list[str]:
    """Join runs of single letters, so "I.L.B." and "I L B" both become "ilb"."""
    merged: list[str] = []
    previous_was_letter = False
    for token in tokens:
        is_letter = len(token) == 1 and token.isalpha()
        if is_letter and previous_was_letter:
            merged[-1] += token
        else:
            merged.append(token)
        previous_was_letter = is_letter
    return merged


def _normalize_phrase(value: str) -> str:
    without_accents = "".join(
        character
        for character in unicodedata.normalize("NFKD", value)
        if not unicodedata.combining(character)
    )
    tokens = _merge_spelled_letters(
        [
            _NUMBER_ALIASES.get(token, token)
            for token in _NON_WORD.sub(" ", without_accents.casefold()).split()
        ]
    )
    normalized_tokens = []
    index = 0
    while index < len(tokens):
        pair = tuple(tokens[index : index + 2])
        alias = _WORD_PAIR_ALIASES.get(pair)
        if alias is not None:
            normalized_tokens.append(alias)
            index += 2
        else:
            normalized_tokens.append(tokens[index])
            index += 1
    return " ".join(normalized_tokens)


def load_keywords(path: Path) -> list[str]:
    phrases = []
    for line in path.read_text(encoding="utf-8").splitlines():
        phrase = line.strip()
        if phrase and not phrase.startswith(("#", ";")):
            phrases.append(phrase)
    return list(dict.fromkeys(phrases))


def detect_phrases(text: str, phrases: list[str]) -> list[str]:
    normalized_text = f" {_normalize_phrase(text)} "
    return [
        phrase
        for phrase in phrases
        if (normalized_phrase := _normalize_phrase(phrase))
        and f" {normalized_phrase} " in normalized_text
    ]


def build_prompt(phrases: list[str]) -> str:
    """Prime Whisper with the phrases we care about so it spells them as expected."""
    return (PROMPT_PREFIX + ", ".join(phrases))[:PROMPT_MAX_CHARS]


def _transcribe_file(
    audio_path: Path, model_name: str, keywords_path: Path | None = None
) -> str:
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError(
            "Whisper is unavailable. Install the project with the transcription extra."
        ) from exc

    if hasattr(os, "nice"):
        os.nice(10)

    model = WhisperModel(
        model_name,
        device="cpu",
        compute_type="int8",
        cpu_threads=1,
        num_workers=1,
    )
    prompt = None
    if keywords_path is not None:
        try:
            prompt = build_prompt(load_keywords(keywords_path))
        except OSError:
            LOGGER.warning("Could not read %s for the Whisper prompt", keywords_path)
    segments, _ = model.transcribe(
        str(audio_path),
        language="en",
        beam_size=1,
        # Skip silence/noise (where Whisper invents text) and stop one bad
        # segment from steering the rest of the clip.
        vad_filter=True,
        condition_on_previous_text=False,
        initial_prompt=prompt,
    )
    return " ".join(segment.text.strip() for segment in segments if segment.text.strip())


def _run_cli() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-model", action="store_true")
    parser.add_argument("--audio", type=Path)
    parser.add_argument("--model")
    parser.add_argument("--keywords", type=Path)
    arguments = parser.parse_args()
    if not arguments.run_model or arguments.audio is None or arguments.model is None:
        parser.error("--run-model requires --audio and --model")

    try:
        text = _transcribe_file(
            arguments.audio, arguments.model, arguments.keywords
        )
    except Exception:
        logging.basicConfig(level=logging.INFO)
        LOGGER.exception("Whisper transcription failed")
        return 1
    print(json.dumps({"text": text}, ensure_ascii=False))
    return 0


class TranscriptionManager:
    def __init__(
        self,
        recordings_dir: Path,
        keywords_path: Path,
        project_dir: Path,
        model_name: str = "base.en",
        transcriber: Callable[[Path, str], str] | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.recordings_dir = recordings_dir
        self.keywords_path = keywords_path
        self.project_dir = project_dir
        self.model_name = model_name
        self._transcriber = transcriber or self._run_whisper_subprocess
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="vhf-transcription"
        )
        self._lock = threading.RLock()
        self._futures: dict[str, Future[None]] = {}

    def _metadata_path(self, recording_id: str) -> Path:
        return self.recordings_dir / recording_id.replace(".wav", TRANSCRIPTION_SUFFIX)

    def _read_state(self, recording_id: str) -> dict[str, object]:
        path = self._metadata_path(recording_id)
        if not path.exists():
            return {"status": "not_started"}
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            LOGGER.warning("Could not read transcription metadata %s: %s", path, exc)
            return {"status": "failed", "error": f"Could not read metadata: {exc}"}
        if not isinstance(state, dict) or not isinstance(state.get("status"), str):
            LOGGER.warning("Invalid transcription metadata format in %s", path)
            return {"status": "failed", "error": "Invalid transcription metadata format"}
        return state

    def get_state(self, recording_id: str) -> dict[str, object]:
        if not RECORDING_NAME.fullmatch(recording_id):
            raise ValueError("Invalid recording ID")
        state = self._read_state(recording_id)
        text = state.get("text")
        if (
            state["status"] == "completed"
            and isinstance(text, str)
            and state.get("phrase_match_version") != PHRASE_MATCH_VERSION
        ):
            state["detected_phrases"] = detect_phrases(
                text, load_keywords(self.keywords_path)
            )
            state["phrase_match_version"] = PHRASE_MATCH_VERSION
            self._write_state(recording_id, state)
        return state

    def list_status(self, recording_id: str) -> dict[str, object]:
        state = self.get_state(recording_id)
        result: dict[str, object] = {
            "transcription_status": state["status"],
        }
        if state.get("error"):
            result["transcription_error"] = state["error"]
        return result

    def request(self, recording_id: str) -> dict[str, object]:
        if not RECORDING_NAME.fullmatch(recording_id):
            raise ValueError("Invalid recording ID")
        audio_path = self.recordings_dir / recording_id
        if not audio_path.is_file():
            raise FileNotFoundError(recording_id)

        with self._lock:
            state = self._read_state(recording_id)
            future = self._futures.get(recording_id)
            if state["status"] == "completed" or (
                state["status"] in {"queued", "processing"}
                and future is not None
                and not future.done()
            ):
                return state

            queued_state: dict[str, object] = {
                "status": "queued",
                "model": self.model_name,
                "updated_at": self._now(),
            }
            self._write_state(recording_id, queued_state)
            try:
                future = self._executor.submit(self._run_job, recording_id)
            except RuntimeError as exc:
                failed_state = {
                    **queued_state,
                    "status": "failed",
                    "error": f"Could not queue transcription: {exc}",
                    "updated_at": self._now(),
                }
                self._write_state(recording_id, failed_state)
                raise
            self._futures[recording_id] = future
            future.add_done_callback(
                lambda completed, item=recording_id: self._forget_future(
                    item, completed
                )
            )
            return queued_state

    def _forget_future(self, recording_id: str, future: Future[None]) -> None:
        with self._lock:
            if self._futures.get(recording_id) is future:
                del self._futures[recording_id]

    def _write_state(self, recording_id: str, state: dict[str, object]) -> None:
        path = self._metadata_path(recording_id)
        temporary_path = path.with_suffix(path.suffix + ".tmp")
        temporary_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary_path.replace(path)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def recover_interrupted_jobs(self) -> None:
        for path in self.recordings_dir.glob(f"*{TRANSCRIPTION_SUFFIX}"):
            recording_id = path.name[: -len(TRANSCRIPTION_SUFFIX)] + ".wav"
            if not RECORDING_NAME.fullmatch(recording_id):
                continue
            state = self._read_state(recording_id)
            if state["status"] in {"queued", "processing"}:
                self._write_state(
                    recording_id,
                    {
                        "status": "failed",
                        "model": state.get("model", self.model_name),
                        "error": "Transcription was interrupted when the app stopped. Retry it manually.",
                        "updated_at": self._now(),
                    },
                )

    def _run_job(self, recording_id: str) -> None:
        audio_path = self.recordings_dir / recording_id
        try:
            if not audio_path.is_file():
                return
            self._write_state(
                recording_id,
                {
                    "status": "processing",
                    "model": self.model_name,
                    "updated_at": self._now(),
                },
            )
            text = self._transcriber(audio_path, self.model_name).strip()
            if not audio_path.is_file():
                return
            phrases = detect_phrases(text, load_keywords(self.keywords_path))
            self._write_state(
                recording_id,
                {
                    "status": "completed",
                    "model": self.model_name,
                    "text": text,
                    "detected_phrases": phrases,
                    "phrase_match_version": PHRASE_MATCH_VERSION,
                    "updated_at": self._now(),
                },
            )
        except Exception as exc:
            LOGGER.exception("Transcription failed for %s", recording_id)
            if audio_path.is_file():
                self._write_state(
                    recording_id,
                    {
                        "status": "failed",
                        "model": self.model_name,
                        "error": f"{type(exc).__name__}: {exc}",
                        "updated_at": self._now(),
                    },
                )

    def _run_whisper_subprocess(self, audio_path: Path, model_name: str) -> str:
        environment = os.environ.copy()
        environment.update(
            {
                "HF_HUB_DISABLE_TELEMETRY": "1",
                "OMP_NUM_THREADS": "1",
                "CT2_INTER_THREADS": "1",
                "CT2_INTRA_THREADS": "1",
            }
        )
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "vhf_history.transcription",
                    "--run-model",
                    "--audio",
                    str(audio_path),
                    "--model",
                    model_name,
                    "--keywords",
                    str(self.keywords_path),
                ],
                cwd=self.project_dir,
                env=environment,
                capture_output=True,
                check=False,
                text=True,
                timeout=self.timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"Whisper did not finish within {self.timeout_seconds:g} seconds "
                "and was stopped. Retry it manually."
            ) from exc
        if result.returncode:
            details = result.stderr.strip()[-2000:]
            raise RuntimeError(
                details or f"Whisper exited with status {result.returncode}"
            )
        try:
            # Libraries may print noise first; our JSON is always the last line.
            output = json.loads(result.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError) as exc:
            raise RuntimeError("Whisper returned invalid output") from exc
        text = output.get("text") if isinstance(output, dict) else None
        if not isinstance(text, str):
            raise RuntimeError("Whisper output did not contain transcription text")
        return text

    def shutdown(self, wait: bool = False) -> None:
        self._executor.shutdown(wait=wait, cancel_futures=True)


if __name__ == "__main__":
    raise SystemExit(_run_cli())
