import datetime

import pytest
from ehforwarderbot import MsgType, coordinator
from telegram import Animation, Chat, Message, PhotoSize, Sticker, Update

from efb_telegram_master.message import ETMMsg
from efb_telegram_master.msg_type import TGMsgType
from efb_telegram_master.utils import chat_id_to_str
from tests.unit.test_live_aggregate_members import handler  # noqa: F401
from tests.unit.test_live_aggregate_runtime import runtime  # noqa: F401


def sticker(is_animated=False, is_video=False):
    return {"sticker": Sticker("id", "unique", 512, 512, is_animated, is_video, Sticker.REGULAR)}


@pytest.mark.parametrize("attachment, slave_type, vendor_specific", [
    (sticker(is_animated=True), MsgType.Animation, {"blueset.telegram.sticker": True}),
    (sticker(is_video=True), MsgType.Animation, {"blueset.telegram.sticker": True}),
    (sticker(), MsgType.Sticker, {}),
    ({"animation": Animation("id", "unique", 1, 1, 1)}, MsgType.Animation, {}),
    ({"photo": [PhotoSize("id", "unique", 1, 1)]}, MsgType.Image, {}),
])
def test_only_moving_stickers_are_marked(handler, monkeypatch, attachment, slave_type, vendor_specific):  # noqa: F811
    monkeypatch.setitem(handler.TYPE_DICT, TGMsgType.AnimatedSticker, MsgType.Animation)
    monkeypatch.setattr(ETMMsg, "_load_file", lambda self: None)
    coordinator.slaves["tests.source"].supported_message_types = set(MsgType)
    message = Message(500, datetime.datetime.now().astimezone(), Chat(-100, "supergroup"), **attachment)
    handler.process_telegram_message(Update(1, message=message), None, chat_id_to_str("tests.source", "group"))
    sent, = handler.sent
    assert (sent.type, sent.vendor_specific) == (slave_type, vendor_specific)
