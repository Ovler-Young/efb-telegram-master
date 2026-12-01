"""The integration fixtures must not leave the bot token in files under the pytest base temp directory."""

import pytest

from efb_telegram_master.paths import get_config_path
from tests import conftest as test_conftest

FAKE_TOKEN = "123456:FAKE-TOKEN-for-fixture-test"
FAKE_AUX_TOKEN = "654321:FAKE-AUX-TOKEN-for-fixture-test"


class _ConfigReadingChannel:
    """Stands in for ``TelegramChannel``: reads its config file when built, as the real one does."""

    channel_id = "blueset.telegram"

    def __init__(self):
        self.config_text = get_config_path(self.channel_id).read_text()


def test_load_test_coordinator_leaves_no_token_on_disk(tmp_path_factory, monkeypatch):
    monkeypatch.setattr(test_conftest, "TelegramChannel", _ConfigReadingChannel)
    monkeypatch.setattr(test_conftest.ehforwarderbot.coordinator, "add_channel", lambda channel: None)

    config = test_conftest.build_channel_config(FAKE_TOKEN, [1], aux_bot_tokens=[FAKE_AUX_TOKEN])
    test_conftest.load_test_coordinator(tmp_path_factory, monkeypatch, config)

    leaked = [
        path
        for path in tmp_path_factory.getbasetemp().rglob("*")
        if path.is_file() and any(token.encode() in path.read_bytes() for token in (FAKE_TOKEN, FAKE_AUX_TOKEN))
    ]
    assert leaked == []


def test_load_test_coordinator_removes_config_when_channel_fails(tmp_path_factory, monkeypatch):
    class _FailingChannel:
        channel_id = "blueset.telegram"

        def __init__(self):
            raise ValueError("bad config")

    monkeypatch.setattr(test_conftest, "TelegramChannel", _FailingChannel)
    config = test_conftest.build_channel_config(FAKE_TOKEN, [1])

    with pytest.raises(ValueError):
        test_conftest.load_test_coordinator(tmp_path_factory, monkeypatch, config)

    assert not any(
        FAKE_TOKEN.encode() in path.read_bytes()
        for path in tmp_path_factory.getbasetemp().rglob("*")
        if path.is_file()
    )
