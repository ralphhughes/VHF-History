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
uv sync --extra dev
uv run uvicorn vhf_history.app:app --host 0.0.0.0 --port 8000
```

## Deploy to the Raspberry Pi

From Windows PowerShell in this project directory, run:

```powershell
.\deploy.ps1
```

The script copies only the application files (not local recordings or virtual
environments) to `/home/ralph/vhf-history` on `ralph@rpi-robot3`, installs
`libportaudio2` and `python3-venv`, creates the project virtual environment,
and installs the Python dependencies. It installs and enables the
`vhf-history` systemd service so the app starts now and after reboot. `sudo`
may prompt for the Pi user's password. Override the host with
`.\deploy.ps1 -SshTarget ralph@another-host`.

Open `http://<device-address>:8000` from a device on your local network. Choose
the USB soundcard input in the interface and press **Use input** if the default
input did not start. The page shows the current capture status and refreshes the
recording list every five seconds. The history table shows each clip's
timestamp, channel, waveform, duration and actions. Deleting a clip permanently
removes it after a confirmation prompt. Use the date filter to find messages
from a particular day.

The interface has no login or encryption. Keep it on a trusted local network
and do not expose port 8000 through a public address or tunnel.

Recordings are stored under `recordings/` by default. Set
`VHF_RECORDINGS_DIR` to use another directory. Clips are mono, 16 kHz WAV;
the USB input is captured at 48 kHz and downsampled for storage. WebRTC Voice
Activity Detection skips non-speech input and keeps a short pre-roll and
trailing pause so the start/end of messages are less likely to be cut off. Long
transmissions are split into clips of at most two minutes. Files are retained
until manually removed.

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
