# VHF History

A local web app that listens to one VHF receiver's audio input, saves voice-activity
segments as WAV files, and provides a time-filtered playback history.

## Important channel limitation

With one manually switched radio and one audio input, the app only hears the
channel currently selected on the radio. After changing channels on the radio,
select the same channel in the web interface; that selection labels new clips
but does not control or identify the radio channel. Simultaneous recording
requires separate receiver audio inputs and is not implemented yet.

## Run on Linux

Install PortAudio development/runtime support using your Linux distribution's
package manager, then install the project with `uv`:

```sh
sudo apt install libportaudio2
uv sync --extra dev --extra transcription
uv run uvicorn vhf_history.app:app --host 0.0.0.0 --port 8000
```

## Deploy to the Raspberry Pi

From Windows PowerShell in this project directory, run:

```powershell
.\deploy.ps1 -SshTarget ralph@rpi-robot3
```

The script copies the application and `keywords.ini` (not local recordings or
virtual environments) to `/home/ralph/vhf-history` on the specified Pi.
The SSH target is mandatory so a previous host is never selected implicitly.
installs `libportaudio2` and `python3-venv`, creates the project virtual
environment, and installs the Python dependencies, including the optional
transcription runtime. The Whisper model downloads only when a user starts the
first transcription. It installs and enables the
`vhf-history` systemd service so the app starts now and after reboot. `sudo`
may prompt for the Pi user's password.

Open `http://<device-address>:8000` from a device on your local network. Choose
the configured USB soundcards are started automatically. **Use input** restarts
all configured capture devices; **Stop input** halts capture without stopping
the web app;
the page displays whether capture is active, stopped, or reporting a warning,
shows recording and partition disk usage, and refreshes the recording list every
five seconds. If no audio arrives from the soundcard for 10 seconds (for example it was unplugged) the status line shows a warning. A clip that cannot be saved (for example a full disk) is reported as a warning but does not stop recording. The history table uses `YYYY-MM-DD` dates and displays at most the
newest 25 matches; use the day filter to narrow older results. Clicking **Play**
opens full-width playback controls beneath that recording. The disk bar
distinguishes recordings, other data and free space. The table shows each clip's
timestamp, channel, waveform, duration and actions. Deleting a clip
permanently removes it immediately. Use the date filter to find messages from a
particular day. Recorder controls and disk details are grouped in the collapsed
**Settings & status** panel, which keeps a compact capture indicator visible.

The interface requires login using `VHF_USERNAME` and `VHF_PASSWORD_HASH`.
Keep it on a trusted local network and do not expose port 8000 through a public
address or tunnel.

## Login and audio input configuration

Copy `.env.example` to `.env`, set a username and session secret, and generate
a password hash:

```sh
python -m vhf_history.auth
```

Paste the printed `pbkdf2_sha256...` value into `VHF_PASSWORD_HASH`. The
browser login session lasts 30 days. Do not commit `.env`; it is ignored by
Git.

`VHF_CHANNEL_DEVICES` maps each channel to a PortAudio device ID, for example:

```dotenv
VHF_CHANNEL_DEVICES=16=0,0=2
```

The app starts one independent recorder for every configured mapping. Device
IDs and mappings must be checked on the target Pi because they may change when
soundcards are reconnected. The web interface no longer selects a device or
radio channel; use the configured mappings instead.

## Manual transcription

Press **Transcribe** on an individual recording to start Whisper. Clips are
never transcribed automatically. A single job runs at a time in a separate,
low-priority CPU process; the first job may download the `base.en` model and
can take several minutes on a Raspberry Pi 4. Transcription competes
with recording for limited CPU and memory, so check the input status afterward.
The model can be changed with `VHF_WHISPER_MODEL`; the default is `base.en`.
A job that runs longer than `VHF_WHISPER_TIMEOUT` seconds (default 600) is stopped and
marked failed so it cannot block the queue. Whisper skips silent stretches and is
primed with the phrases in `keywords.ini`; spoken numbers ("channel zero") and
spelled initials ("I.L.B.") match their digit/letter forms.

Completed jobs expose the full transcript and any matched phrases through
**Info**. Phrase matching uses the newline-separated entries in `keywords.ini`
and is case-insensitive and accent-insensitive. Results are saved beside each
WAV as a `.transcription.json` file and are removed when the recording is
deleted. Failed jobs can be retried manually.

Recordings are stored under `recordings/` by default. Set
`VHF_RECORDINGS_DIR` to use another directory. Clips are mono, 16 kHz WAV;
the USB input is captured at 48 kHz and downsampled for storage. WebRTC Voice
Activity Detection uses its most aggressive setting, requires several
speech-classified frames to start a clip, and discards clips with under 240 ms
of detected speech. This reduces false clips from clicks, but cannot guarantee
that persistent interference will never resemble speech. Clips keep a 300 ms
pre-roll and 1.5 s trailing pause so message beginnings and endings are less
likely to be cut off. Long transmissions are split into clips of at most two
minutes. Files are retained until manually removed.

The app starts capture from the system's default input on launch. If capture
cannot start, the error is shown in the page; select an available audio input
and try again. The selected soundcard must support 48 kHz mono input.
Use a suitable isolated/attenuated output from the radio; do not connect
speaker-level output directly to a line-level input unless the equipment is
designed for it.

## Tests

```sh
uv run pytest
```
