from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class ChannelDeviceMapping:
    channel: str
    device_id: int


def load_project_env(project_dir: Path) -> None:
    load_dotenv(project_dir / ".env")


def parse_channel_device_mapping(value: str) -> dict[str, int]:
    mappings: dict[str, int] = {}
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            channel, raw_device_id = item.split("=", 1)
            channel = channel.strip()
            device_id = int(raw_device_id.strip())
        except ValueError as exc:
            raise ValueError(
                "VHF_CHANNEL_DEVICES must use channel=device-id entries"
            ) from exc
        if channel not in {"0", "16", "31"}:
            raise ValueError(f"Unsupported channel in device mapping: {channel}")
        if device_id < 0:
            raise ValueError("Audio device IDs cannot be negative")
        if channel in mappings:
            raise ValueError(f"Channel {channel} is configured more than once")
        mappings[channel] = device_id

    if not mappings:
        raise ValueError("VHF_CHANNEL_DEVICES must configure at least one channel")
    return mappings


def configured_channel_devices() -> dict[str, int]:
    return parse_channel_device_mapping(
        os.environ.get("VHF_CHANNEL_DEVICES", "16=0")
    )
