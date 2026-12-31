import pytest

from vhf_history.config import parse_channel_device_mapping


def test_channel_device_mapping_is_parsed_for_multiple_cards() -> None:
    assert parse_channel_device_mapping("16=0,0=2") == {"16": 0, "0": 2}


def test_channel_device_mapping_rejects_unknown_or_duplicate_channels() -> None:
    with pytest.raises(ValueError):
        parse_channel_device_mapping("62=0")
    with pytest.raises(ValueError):
        parse_channel_device_mapping("16=0,16=2")
