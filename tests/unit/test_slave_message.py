from io import BytesIO
import os
import tempfile
import threading
import time
import pytest
from pytest import fixture
from telegram import InlineKeyboardMarkup, InlineKeyboardButton, InputMediaDocument, InputMediaPhoto
from telegram.constants import FileSizeLimit
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from typing import cast
from PIL import Image
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from ehforwarderbot import Message, Chat
from ehforwarderbot.constants import MsgType
from ehforwarderbot.chat import ChatMember
from ehforwarderbot.types import MessageID, ReactionName
from efb_telegram_master import TelegramChannel
from efb_telegram_master.constants import Emoji
from efb_telegram_master.outbound import RequiredSenderUnavailableError
from efb_telegram_master.qq_sticker import VENDOR_KEY
from efb_telegram_master.slave_message import SlaveMessageProcessor
from tests.unit.test_live_aggregate import idle_live_aggregation


def test_slave_message_reaction_footer(slave):
    # No content should be returned if no reaction is available
    assert not SlaveMessageProcessor.build_reactions_footer({})

    # Footer should contain the reaction name and number of reactors
    reactions = {
        ReactionName("__reaction_a__"):
            [slave.chat_with_alias, slave.chat_without_alias],
        ReactionName("__reaction_b__"):
            [slave.chat_with_alias],
        ReactionName("__reaction_c__"): []
    }
    footer = SlaveMessageProcessor.build_reactions_footer(reactions)
    assert "__reaction_a__" in footer
    assert "2" in footer
    assert "__reaction_b__" in footer
    assert "1" in footer
    assert "__reaction_c__" not in footer

    # Footer should be empty if no reaction name gives any value.
    footer = SlaveMessageProcessor.build_reactions_footer({
        ReactionName("__reaction_x__"): []
    })
    assert not footer


def test_mock_slave_message_keeps_file_snapshot_after_producer_closes(slave, tmp_path):
    source = tmp_path / "photo.png"
    source.write_bytes(b"image-bytes")
    original = Message(
        chat=slave.chat_with_alias,
        author=slave.chat_with_alias.self,
        type=MsgType.Image,
        file=source.open("rb"),
        filename=source.name,
        mime="image/png",
    )

    slave.send_message(original)
    original.file.close()
    queued = slave.messages.get_nowait()

    assert queued is not original
    assert queued.filename == "photo.png"
    assert queued.mime == "image/png"
    assert queued.file is not None
    assert queued.file.read() == b"image-bytes"


@fixture(scope="module")
def generate_message_template(channel):
    return channel.slave_messages.generate_message_template


@fixture(scope="module")
def private(slave):
    return slave.chat_with_alias


@fixture(scope="module")
def group(slave):
    return slave.group


@fixture(scope="module")
def group_member(slave):
    # Ensure the chat should have an alias
    for i in slave.group.members:
        if i.alias:
            return i
    return slave.group.members[0]


def build_dummy_message(chat: Chat, author: ChatMember) -> Message:
    message = Message()
    message.chat = chat
    message.author = author
    return message


REMOTE_IMAGE_URL = "https://example.com/images/photo.jpg"


def build_remote_image_message(remote_image_url: str = REMOTE_IMAGE_URL) -> Message:
    message = Message()
    message.uid = MessageID("__remote_image_msg__")
    message.type = MsgType.Image
    message.text = "remote <image>"
    message.chat = SimpleNamespace(module_id="tests.mocks.slave", uid="__chat_id__")
    message.file = None
    message.path = None
    message.mime = None
    message.filename = None
    message.edit_media = False
    message.commands = None
    message.substitutions = None
    message.vendor_specific = {
        SlaveMessageProcessor.REMOTE_IMAGE_URL_VENDOR_KEY: remote_image_url,
    }
    return message


def build_slave_message_processor() -> SlaveMessageProcessor:
    processor = object.__new__(SlaveMessageProcessor)
    processor._collected_parts, processor._collected_parts_lock = {}, threading.RLock()
    processor.bot = Mock()
    processor.bot._cleanup_tls = SimpleNamespace(pending_cleanup=[])
    processor.bot.bot_pool = SimpleNamespace(bots=[SimpleNamespace(bot_id=1), SimpleNamespace(bot_id=2)])
    processor.flag = Mock(side_effect=lambda flag_name: "emoji" if flag_name == "default_media_prompt" else False)
    processor.logger = Mock()
    processor.channel = cast(TelegramChannel, SimpleNamespace(config={"admins": [1]}, flag=processor.flag))
    processor._make_send_kwargs = Mock(return_value={
        "_send_mode": "blocking",
        "_slave_id": "tests.mocks.slave __chat_id__",
    })
    return processor


def build_duplicate_test_processor() -> SlaveMessageProcessor:
    processor = object.__new__(SlaveMessageProcessor)
    processor._collected_parts, processor._collected_parts_lock = {}, threading.RLock()
    processor.bot = SimpleNamespace(live_aggregation=idle_live_aggregation())
    processor.db = Mock()
    processor.db.get_source_message_logs.return_value = []
    processor.flag = Mock(return_value=False)
    processor.logger = Mock()
    setattr(processor, "get_slave_msg_dest", Mock(return_value=("__template__", (123, None))))
    setattr(processor, "is_silent", Mock(return_value=False))
    setattr(processor, "dispatch_message", Mock())
    processor._pending_slave_messages = set()
    processor._pending_slave_messages_lock = threading.Lock()
    return processor


def build_duplicate_test_message(uid: str = "__msg_id__") -> SimpleNamespace:
    return SimpleNamespace(
        uid=uid,
        edit=False,
        type=MsgType.Text,
        commands=None,
        chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat_id__"),
        vendor_specific={},
    )


def build_stopping_channel() -> TelegramChannel:
    channel = TelegramChannel.__new__(TelegramChannel)
    channel.logger = Mock()
    channel.slave_messages = Mock()
    channel.bot_manager = SimpleNamespace(_stopping=False)
    channel._stop_polling_called = True
    return channel


def test_channel_drops_slave_message_while_stopping():
    channel = build_stopping_channel()
    message = SimpleNamespace(uid="__late_msg__")

    result = TelegramChannel.send_message(channel, message)

    assert result is message
    channel.slave_messages.send_message.assert_not_called()


def test_channel_drops_slave_status_while_stopping():
    channel = build_stopping_channel()
    status = SimpleNamespace()

    result = TelegramChannel.send_status(channel, status)

    assert result is None
    channel.slave_messages.send_status.assert_not_called()


def test_channel_drops_slave_message_after_bot_manager_shutdown_starts():
    channel = build_stopping_channel()
    channel._stop_polling_called = False
    channel.bot_manager._stopping = True
    message = SimpleNamespace(uid="__late_msg__")

    result = TelegramChannel.send_message(channel, message)

    assert result is message
    channel.slave_messages.send_message.assert_not_called()


def test_make_send_kwargs_use_slave_target_for_new_message():
    processor = SlaveMessageProcessor.__new__(SlaveMessageProcessor)
    message = SimpleNamespace(
        vendor_specific={},
        commands=[],
        edit=False,
        type=MsgType.Text,
        chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat_id__"),
    )

    kwargs = SlaveMessageProcessor._make_send_kwargs(processor, message, None)

    assert kwargs == {
        "_send_mode": "eventual",
        "_slave_id": "tests.mocks.slave __chat_id__",
    }


@pytest.mark.parametrize("kind, size, marked, mode", [
    (MsgType.File, 99_999_999, False, "eventual"), (MsgType.File, 100_000_000, False, "low"),
    (MsgType.Video, 99_999_999, False, "eventual"), (MsgType.Video, 100_000_000, False, "low"),
    (MsgType.Image, 1, False, "eventual"), (MsgType.Image, 1, True, "low"), (MsgType.Animation, 1, True, "low"),
])
def test_marked_pictures_and_large_files_get_the_low_mode(kind, size, marked, mode):
    processor = SlaveMessageProcessor.__new__(SlaveMessageProcessor)
    message = SimpleNamespace(
        vendor_specific={VENDOR_KEY: marked}, commands=[], edit=False, type=kind, text="",
        chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat_id__"),
    )
    with tempfile.TemporaryFile() as message.file:
        message.file.truncate(size)
        assert processor._make_send_kwargs(message)["_send_mode"] == mode
        assert processor._make_send_kwargs(message, (1, 2))["_send_mode"] == "blocking"


def test_make_send_kwargs_preserve_forced_send_mode():
    processor = SlaveMessageProcessor.__new__(SlaveMessageProcessor)
    message = SimpleNamespace(
        vendor_specific={"_force_send_mode": "blocking"},
        commands=[],
        chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat_id__"),
    )

    kwargs = SlaveMessageProcessor._make_send_kwargs(processor, message, None)

    assert kwargs == {
        "_send_mode": "blocking",
        "_slave_id": "tests.mocks.slave __chat_id__",
    }


def test_make_send_kwargs_attach_db_context_when_dispatch_sets_callback():
    processor = SlaveMessageProcessor.__new__(SlaveMessageProcessor)
    processor.chat_manager = Mock()
    on_complete = Mock()
    message = SimpleNamespace(
        vendor_specific={},
        commands=[],
        edit=False,
        type=MsgType.Text,
        chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat_id__"),
    )
    etm_msg = Mock()

    with patch("efb_telegram_master.slave_message.ETMMsg.from_efbmsg", return_value=etm_msg):
        kwargs = SlaveMessageProcessor._make_send_kwargs(processor, message, None, on_complete=on_complete)

    db_context = kwargs["_queued_db_log_context"]
    assert kwargs["_send_mode"] == "eventual"
    assert db_context.etm_msg is etm_msg
    assert db_context.old_msg_id is None
    assert db_context.on_complete is on_complete


def test_make_send_kwargs_keep_slave_target_for_blocking_mode():
    processor = SlaveMessageProcessor.__new__(SlaveMessageProcessor)
    message = SimpleNamespace(
        chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat_id__"),
    )

    kwargs = SlaveMessageProcessor._make_send_kwargs(processor, message, mode='blocking')

    assert kwargs == {
        "_send_mode": "blocking",
        "_slave_id": "tests.mocks.slave __chat_id__",
    }


def test_get_slave_msg_dest_caches_known_forum_chat_info():
    processor = SlaveMessageProcessor.__new__(SlaveMessageProcessor)
    chat_uid = "tests.mocks.slave __chat_id__"
    tg_chat = "telegram -100123"

    def get_chat_assoc(*, slave_uid=None, master_uid=None):
        if slave_uid == chat_uid:
            return [tg_chat]
        if master_uid == tg_chat:
            return [chat_uid]
        return []

    processor.channel = SimpleNamespace(
        config={"admins": [1]},
        topic_group=-100999,
        chat_binding=SimpleNamespace(_topic_mutex=threading.RLock(), create_topic=Mock(return_value=55),
                                     sync_chat_title=Mock(), sync_chat_photo=Mock()),
    )
    processor.bot = SimpleNamespace(get_chat_info=Mock(return_value=SimpleNamespace(is_forum=True)))
    processor.db = SimpleNamespace(
        get_chat_assoc=Mock(side_effect=get_chat_assoc),
        get_topic_thread_id=Mock(return_value=55),
    )
    processor.chat_manager = SimpleNamespace(
        update_chat_obj=lambda chat: chat,
        get_or_enrol_member=lambda chat, author: author,
    )
    processor.chat_dest_cache = SimpleNamespace(get=Mock(return_value=chat_uid), remove=Mock())
    processor.generate_message_template = Mock(return_value="template")
    processor.logger = Mock()
    processor._known_forum_chat_ids = {}
    processor._known_forum_chat_ids_lock = threading.Lock()

    message_1 = SimpleNamespace(
        uid="message-1",
        chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat_id__"),
        author=SimpleNamespace(),
    )
    message_2 = SimpleNamespace(
        uid="message-2",
        chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat_id__"),
        author=SimpleNamespace(),
    )

    assert processor.get_slave_msg_dest(message_1) == ("template", (-100123, 55))
    assert processor.get_slave_msg_dest(message_2) == ("template", (-100123, 55))

    processor.bot.get_chat_info.assert_called_once_with(-100123)
    assert processor.channel.chat_binding.create_topic.call_count == 2
    assert -100123 in processor._known_forum_chat_ids

    processor._known_forum_chat_ids[-100123] = time.monotonic() - processor.FORUM_CHAT_CACHE_TTL - 1
    message_3 = SimpleNamespace(
        uid="message-3",
        chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat_id__"),
        author=SimpleNamespace(),
    )

    assert processor.get_slave_msg_dest(message_3) == ("template", (-100123, 55))
    assert processor.bot.get_chat_info.call_count == 2
    assert processor.channel.chat_binding.create_topic.call_count == 3


def test_duplicate_slave_message_pending_is_skipped():
    processor = build_duplicate_test_processor()
    message = build_duplicate_test_message()
    key = ("tests.mocks.slave __chat_id__", "__msg_id__")
    processor._pending_slave_messages.add(key)

    result = SlaveMessageProcessor.send_message(processor, message)

    assert result is message
    processor.db.get_msg_log.assert_not_called()
    processor.get_slave_msg_dest.assert_not_called()
    processor.dispatch_message.assert_not_called()


def test_new_slave_message_claims_pending_before_dispatch():
    processor = build_duplicate_test_processor()
    message = build_duplicate_test_message()
    key = ("tests.mocks.slave __chat_id__", "__msg_id__")

    result = SlaveMessageProcessor.send_message(processor, message)

    assert result is message
    assert key in processor._pending_slave_messages
    processor.db.get_msg_log.assert_not_called()
    processor.dispatch_message.assert_called_once_with(
        message, "__template__", None, 123, None, False, dedupe_key=key,
    )


def test_undelivered_slave_message_releases_pending_claim():
    processor = build_duplicate_test_processor()
    processor.is_silent.return_value = None
    message = build_duplicate_test_message()
    key = ("tests.mocks.slave __chat_id__", "__msg_id__")

    result = SlaveMessageProcessor.send_message(processor, message)

    assert result is message
    assert key not in processor._pending_slave_messages
    processor.db.get_msg_log.assert_not_called()
    processor.dispatch_message.assert_not_called()


def test_slave_message_generate_common_private(generate_message_template, private):
    message = build_dummy_message(private, private.other)
    header = generate_message_template(message, False)
    assert private.name in header
    assert private.alias in header
    assert private.channel_emoji in header
    assert Emoji.USER in header


def test_slave_message_generate_common_private_self(generate_message_template, private):
    message = build_dummy_message(private, private.self)
    header = generate_message_template(message, False)
    assert private.name in header
    assert private.alias in header
    assert private.channel_emoji in header
    assert private.self.name in header
    assert Emoji.USER in header


def test_slave_message_generate_common_linked(generate_message_template, private):
    message = build_dummy_message(private, private.other)
    header = generate_message_template(message, True)
    assert not header


def test_slave_message_generate_common_linked_self(generate_message_template, private):
    message = build_dummy_message(private, private.self)
    header = generate_message_template(message, True)
    assert private.name not in header
    assert private.alias not in header
    assert private.channel_emoji not in header
    assert private.self.name in header
    assert Emoji.USER not in header


def test_slave_message_generate_group_private(generate_message_template, group, group_member):
    message = build_dummy_message(group, group_member)
    header = generate_message_template(message, False)
    assert group.name in header
    assert group.alias in header
    assert group.channel_emoji in header
    assert group_member.name in header
    assert group_member.alias in header
    assert Emoji.GROUP in header


def test_slave_message_generate_group_private_self(generate_message_template, group):
    message = build_dummy_message(group, group.self)
    header = generate_message_template(message, False)
    assert group.name in header
    assert group.alias in header
    assert group.channel_emoji in header
    assert group.self.name in header
    assert Emoji.GROUP in header


def test_slave_message_generate_group_linked(generate_message_template, group, group_member):
    message = build_dummy_message(group, group_member)
    header = generate_message_template(message, True)
    assert group.name not in header
    assert group.alias not in header
    assert group.channel_emoji not in header
    assert Emoji.GROUP not in header
    assert group_member.name in header
    assert group_member.alias in header


def test_slave_message_generate_group_linked_self(generate_message_template, group):
    message = build_dummy_message(group, group.self)
    header = generate_message_template(message, True)
    assert group.name not in header
    assert group.alias not in header
    assert group.channel_emoji not in header
    assert Emoji.GROUP not in header
    assert group.self.name in header


@fixture(scope="module")
def build_inline_keyboard(channel):
    return channel.slave_messages.build_chat_info_inline_keyboard


def keyboard_to_sequence(markup: InlineKeyboardMarkup) -> str:
    x = []
    for row in markup.inline_keyboard:
        x.append(f"[{', '.join(button.text for button in row)}]")
    return f"[{', '.join(x)}]"


def test_build_inline_keyboard_empty(build_inline_keyboard, private):
    msg = build_dummy_message(private, private.other)
    keyboard = build_inline_keyboard(msg, "", "", None)
    seq = keyboard_to_sequence(keyboard)
    assert seq == '[]'


def test_build_inline_keyboard_full(build_inline_keyboard, private):
    msg = build_dummy_message(private, private.other)
    msg.text = "__text__"
    keyboard = build_inline_keyboard(msg, "__template__", "__reactions__", None)
    seq = keyboard_to_sequence(keyboard)
    assert "__text__" in seq
    assert "__template__" in seq
    assert "__reactions__" in seq


def test_build_inline_keyboard_existing_buttons(build_inline_keyboard, private):
    msg = build_dummy_message(private, private.other)
    msg.text = "__text__"
    markup = InlineKeyboardMarkup.from_row([
        InlineKeyboardButton("__button_a__"),
        InlineKeyboardButton("__button_b__"),
    ])
    keyboard = build_inline_keyboard(msg, "__template__", "__reactions__", markup)
    seq = keyboard_to_sequence(keyboard)
    assert "__button_a__" in seq
    assert "__button_b__" in seq
    assert "__text__" in seq
    assert "__template__" in seq
    assert "__reactions__" in seq


def test_slave_message_image_sends_remote_image_url():
    processor = build_slave_message_processor()
    processor.bot.send_photo.return_value = "__telegram_message__"
    msg = build_remote_image_message()

    result = processor.slave_message_image(
        msg, 100, 200, "__template__", "__reactions__",
        target_msg_id=300, silent=True
    )

    assert result == "__telegram_message__"
    processor.bot.send_photo.assert_called_once_with(
        100,
        REMOTE_IMAGE_URL,
        prefix="__template__",
        suffix="__reactions__",
        caption="remote &lt;image&gt;",
        parse_mode="HTML",
        reply_to_message_id=300,
        message_thread_id=200,
        reply_markup=None,
        disable_notification=True,
        _fallback_to_document=False,
        _send_mode="blocking",
        _slave_id="tests.mocks.slave __chat_id__",
    )
    processor.bot.send_document.assert_not_called()


def test_slave_message_image_sends_placeholder_when_remote_image_url_fails():
    processor = build_slave_message_processor()
    processor.bot.send_photo.side_effect = [
        BadRequest("failed to get HTTP URL content"),
        "__placeholder_message__",
    ]
    msg = build_remote_image_message()

    result = processor.slave_message_image(msg, 100, None, "__template__", "__reactions__")

    assert result == "__placeholder_message__"
    assert processor.bot.send_photo.call_count == 2
    first_call, second_call = processor.bot.send_photo.call_args_list
    assert first_call.args[1] == REMOTE_IMAGE_URL
    assert first_call.kwargs["_fallback_to_document"] is False
    assert first_call.kwargs["_slave_id"] == "tests.mocks.slave __chat_id__"
    assert hasattr(second_call.args[1], "read")
    assert second_call.kwargs["caption"] == "remote &lt;image&gt;"
    assert second_call.kwargs["_send_mode"] == "blocking"
    # Both the failed URL send and the fallback placeholder must carry the
    # queue DB-log context so the visible message is persisted durably.
    assert processor._make_send_kwargs.call_count == 2
    assert processor._make_send_kwargs.call_args.kwargs == {
        "mode": "blocking",
        "on_complete": None,
    }
    processor.bot.send_document.assert_not_called()


def test_dispatch_message_defers_write_when_queue_logged_durably():
    processor = object.__new__(SlaveMessageProcessor)
    processor._collected_parts, processor._collected_parts_lock = {}, threading.RLock()
    processor.logger = Mock()
    processor.db = Mock()
    processor.bot = Mock()
    processor.chat_manager = Mock()
    processor.channel = SimpleNamespace(commands=Mock())
    processor.flag = Mock(return_value=False)
    message = build_remote_image_message()
    receipt = SimpleNamespace(durable_db_logged=True)

    with patch.object(SlaveMessageProcessor, "slave_message_image", return_value=receipt):
        SlaveMessageProcessor.dispatch_message(
            processor, message, "__template__", None, 100, None,
        )

    # The durable queue already owns the MsgLog write; the lossy post-send
    # write path must not run again.
    processor.bot.write_db_mapping.assert_not_called()


def test_slave_message_image_edits_remote_image_url_media():
    processor = build_slave_message_processor()
    processor.bot.edit_message_media.return_value = "__edited_message__"
    msg = build_remote_image_message()
    msg.text = ""
    msg.edit_media = True

    result = processor.slave_message_image(msg, 100, None, "", "", old_msg_id=(100, 10))

    assert result == "__edited_message__"
    media = processor.bot.edit_message_media.call_args.kwargs["media"]
    assert isinstance(media, InputMediaPhoto)
    assert media.media == REMOTE_IMAGE_URL
    processor.bot.edit_message_caption.assert_not_called()


def build_media_edit_processor() -> SlaveMessageProcessor:
    processor = build_duplicate_test_processor()
    processor._aggregate_source_edit = Mock(return_value=False)
    processor.bot._outbound_queue = SimpleNamespace(single_sources=lambda low_only: {})
    return processor


def build_media_edit_message(edit_media: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        uid="__msg_id__",
        edit=True,
        edit_media=edit_media,
        type=MsgType.Image,
        file=None,
        chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat_id__"),
        vendor_specific=None,
    )


def test_media_edit_lands_where_the_source_was_sent_when_the_chat_moved():
    processor = build_media_edit_processor()
    processor.db.resolve_source_member.return_value = None
    processor.db.get_source_message_logs.return_value = [
        SimpleNamespace(aggregate={"children": []}, master_msg_id="123.40"),
        SimpleNamespace(aggregate=None, master_msg_id="-100999.5", master_msg_id_alt=None, sender_bot_id="777"),
        SimpleNamespace(aggregate=None, master_msg_id="-100888.2", master_msg_id_alt=None, sender_bot_id=None),
    ]
    message = build_media_edit_message()

    SlaveMessageProcessor.send_message(processor, message)

    processor.db.get_source_message_logs.assert_called_once_with("tests.mocks.slave __chat_id__", "__msg_id__")
    processor.dispatch_message.assert_called_once_with(
        message, "__template__", (-100999, 5), 123, None, False, dedupe_key=None,
    )
    assert message.vendor_specific == {"_edit_in_place": True, "_sender_bot_id": "777"}


@pytest.mark.parametrize("edit_media, resolved, old_msg_id", (
    (True, (SimpleNamespace(master_msg_id="123.7", master_msg_id_alt=None, sender_bot_id=None), None), (123, 7)),
    (False, None, None),
))
def test_edits_in_the_current_destination_or_without_media_keep_their_route(edit_media, resolved, old_msg_id):
    processor = build_media_edit_processor()
    processor.db.resolve_source_member.return_value = resolved
    message = build_media_edit_message(edit_media)

    SlaveMessageProcessor.send_message(processor, message)

    processor.db.get_source_message_logs.assert_not_called()
    processor.dispatch_message.assert_called_once_with(
        message, "__template__", old_msg_id, 123, None, False, dedupe_key=None,
    )
    assert not (message.vendor_specific or {}).get("_edit_in_place")


@pytest.mark.parametrize("remote", (False, True))
def test_refused_media_edit_in_place_sends_nothing(remote, tmp_path):
    processor = build_slave_message_processor()
    processor.bot.edit_message_media.side_effect = BadRequest("Message to edit not found")
    processor.process_file_obj = Mock(return_value="__file__")
    processor._cleanup_pending_local_api_files = Mock()
    msg = build_remote_image_message()
    msg.text = ""
    msg.edit_media = True
    msg.vendor_specific["_edit_in_place"] = True
    if not remote:
        path = tmp_path / "image.png"
        Image.new("RGB", (8, 8)).save(path)
        msg.vendor_specific.pop(SlaveMessageProcessor.REMOTE_IMAGE_URL_VENDOR_KEY)
        msg.path, msg.file = str(path), BytesIO(path.read_bytes())

    result = processor.slave_message_image(msg, 123, None, "", "", old_msg_id=(-100999, 5))

    assert result is None
    assert processor.bot.edit_message_media.call_count == 3
    processor.bot.send_photo.assert_not_called()
    processor.bot.send_document.assert_not_called()
    processor.bot.send_message.assert_not_called()
    processor.logger.warning.assert_called_once()


@pytest.mark.parametrize("extra_bytes, as_file", ((0, False), (1, True)))
def test_picture_over_the_size_limit_of_photos_goes_out_as_a_file(extra_bytes, as_file, tmp_path):
    processor = build_slave_message_processor()
    path = tmp_path / "image.png"
    Image.new("RGB", (8, 8)).save(path)
    os.truncate(path, FileSizeLimit.PHOTOSIZE_UPLOAD + extra_bytes)
    msg = build_remote_image_message()
    msg.vendor_specific, msg.path, msg.filename = {}, path, "image.png"

    msg.file = path.open("rb")
    processor.slave_message_image(msg, 100, None, "Alice:", "", target_msg_id=300)

    sent, unused = processor.bot.send_photo, processor.bot.send_document
    if as_file:
        sent, unused = unused, sent
    sent.assert_called_once()
    unused.assert_not_called()
    kwargs = sent.call_args.kwargs
    assert (kwargs["prefix"], kwargs["caption"], kwargs["reply_to_message_id"]) == ("Alice:", "remote &lt;image&gt;", 300)

    msg.file, msg.edit_media = path.open("rb"), True
    processor.slave_message_image(msg, 100, None, "Alice:", "", old_msg_id=(100, 10))

    media = processor.bot.edit_message_media.call_args.kwargs["media"]
    assert isinstance(media, InputMediaDocument if as_file else InputMediaPhoto)


@pytest.mark.parametrize("has_file", (True, False))
@pytest.mark.parametrize("method_name, size", (
    ("slave_message_image", 1000),
    ("slave_message_image", FileSizeLimit.PHOTOSIZE_UPLOAD + 1),
    ("slave_message_animation", 1000),
))
def test_text_of_a_sent_picture_is_edited_without_its_file(method_name, size, has_file, tmp_path):
    processor = build_slave_message_processor()
    msg = build_remote_image_message()
    with tempfile.NamedTemporaryFile(suffix=".png", dir=tmp_path) as file:
        Image.new("RGB", (8, 8)).save(file, "PNG")
        file.truncate(size)
        file.seek(0)
        msg.vendor_specific, msg.file, msg.path, msg.filename = {}, file, file.name, "image.png"
        getattr(processor, method_name)(msg, 100, None, "Alice:", "")
        assert file.closed and not os.path.exists(msg.path)
    processor.bot.reset_mock()

    msg.text = "new text"
    if not has_file:
        msg.file = msg.path = None
    result = getattr(processor, method_name)(msg, 100, None, "Alice:", "[+1]", old_msg_id=(100, 10))

    assert result is processor.bot.edit_message_caption.return_value
    kwargs = processor.bot.edit_message_caption.call_args.kwargs
    assert (kwargs["chat_id"], kwargs["message_id"]) == (100, 10)
    assert (kwargs["prefix"], kwargs["caption"], kwargs["suffix"]) == ("Alice:", "new text", "[+1]")
    processor.bot.edit_message_media.assert_not_called()


def build_in_place_animation_message(tmp_path) -> SimpleNamespace:
    path = tmp_path / "anim.gif"
    path.write_bytes(b"GIF89a")
    return SimpleNamespace(
        uid=MessageID("__anim__"), type=MsgType.Animation, path=str(path), mime="image/gif", text="",
        file=BytesIO(b"GIF89a"), filename="anim.gif", edit_media=True,
        vendor_specific={"_edit_in_place": True},
    )


def test_refused_animation_edit_in_place_sends_nothing(tmp_path):
    processor = build_slave_message_processor()
    processor.bot.edit_message_media.side_effect = BadRequest("message to edit not found")
    processor.process_file_obj = Mock(return_value="__file__")
    processor._cleanup_pending_local_api_files = Mock()
    msg = build_in_place_animation_message(tmp_path)

    result = processor.slave_message_animation(msg, 123, None, "", "", old_msg_id=(-100999, 5))

    assert result is None
    processor.bot.send_animation.assert_not_called()
    processor.bot.send_message.assert_not_called()
    processor.logger.warning.assert_called_once()


@pytest.mark.parametrize("header, reactions", (("Alice:", ""), ("", "[+1]"), ("", "")))
def test_animation_without_text_keeps_its_header_and_reactions_when_its_media_is_edited(header, reactions, tmp_path):
    processor = build_slave_message_processor()
    msg = build_in_place_animation_message(tmp_path)

    result = processor.slave_message_animation(msg, 123, None, header, reactions, old_msg_id=(-100999, 5))

    if header or reactions:
        assert result is processor.bot.edit_message_caption.return_value
        caption = processor.bot.edit_message_caption.call_args.kwargs
        assert (caption["prefix"], caption["caption"], caption["suffix"]) == (header, "", reactions)
    else:  # Telegram refuses to set an empty caption on a message that has none.
        assert result is processor.bot.edit_message_media.return_value
        processor.bot.edit_message_caption.assert_not_called()


@pytest.mark.parametrize("method_name", ("slave_message_image", "slave_message_animation"))
@pytest.mark.parametrize("first_refusal", (
    BadRequest("Message to edit not found"), RequiredSenderUnavailableError("required_sender_unavailable"),
))
def test_media_edit_in_place_finds_the_auxiliary_bot_that_sent_the_message(method_name, first_refusal, tmp_path):
    processor = build_slave_message_processor()
    uploads = []

    def edit_media(media, _sender_bot_id=None, **kwargs):
        uploads.append((_sender_bot_id, media.media.input_file_content))
        if _sender_bot_id != "2":
            raise first_refusal if _sender_bot_id else BadRequest("Message media can't be edited")

    processor.bot.edit_message_media.side_effect = edit_media
    processor.html_substitutions = Mock(return_value="caption")
    msg = build_in_place_animation_message(tmp_path)
    msg.text = "caption"

    result = getattr(processor, method_name)(msg, 123, None, "", "", old_msg_id=(-100999, 5))

    assert uploads == [(None, b"GIF89a"), ("1", b"GIF89a"), ("2", b"GIF89a")]
    assert result is processor.bot.edit_message_caption.return_value
    assert processor.bot.edit_message_caption.call_args.kwargs["_sender_bot_id"] == "2"


@pytest.mark.parametrize("vendor_specific, error", (
    ({"_edit_in_place": True}, "Wrong file identifier/http url specified"),
    ({"_edit_in_place": True, "_sender_bot_id": "2"}, "Message to edit not found"),
    ({}, "Message to edit not found"),
))
def test_other_refused_media_edits_try_no_other_bot(vendor_specific, error, tmp_path):
    processor = build_slave_message_processor()
    processor.bot.edit_message_media.side_effect = BadRequest(error)
    msg = build_in_place_animation_message(tmp_path)
    msg.vendor_specific = vendor_specific

    processor.slave_message_image(msg, 123, None, "", "", old_msg_id=(-100999, 5))

    processor.bot.edit_message_media.assert_called_once()


@pytest.mark.parametrize("method_name", ("slave_message_image", "slave_message_animation"))
def test_oversize_media_edit_in_place_posts_no_notice(method_name, tmp_path):
    processor = build_slave_message_processor()
    processor.check_file_size = Mock(return_value="__file_too_large__")
    processor.process_file_obj = Mock(return_value="__file__")
    processor._cleanup_pending_local_api_files = Mock()
    msg = build_in_place_animation_message(tmp_path)
    msg.type = MsgType.Image if method_name == "slave_message_image" else MsgType.Animation
    msg.text = "caption"
    processor.html_substitutions = Mock(return_value="caption")

    getattr(processor, method_name)(msg, 123, None, "", "", old_msg_id=(-100999, 5))

    processor.bot.send_message.assert_not_called()
    processor.bot.edit_message_media.assert_not_called()
    assert "__file_too_large__" in processor.logger.warning.call_args.args


def test_slave_message_file_sends_remote_image_url_as_document():
    remote_image_url = "https://example.com/images/photo;1.jpg"
    processor = build_slave_message_processor()
    processor.bot.send_document.return_value = "__telegram_message__"
    msg = build_remote_image_message(remote_image_url)

    result = processor.slave_message_file(
        msg, 100, None, "__template__", "__reactions__",
        target_msg_id=300, silent=True
    )

    assert result == "__telegram_message__"
    processor.bot.send_document.assert_called_once_with(
        100,
        remote_image_url,
        prefix="__template__",
        suffix="__reactions__",
        caption="remote &lt;image&gt;",
        parse_mode="HTML",
        filename="photo 1.jpg",
        reply_to_message_id=300,
        message_thread_id=None,
        reply_markup=None,
        disable_notification=True,
        _send_mode="blocking",
        _slave_id="tests.mocks.slave __chat_id__",
    )


def test_slave_message_file_sends_placeholder_when_remote_document_url_fails():
    processor = build_slave_message_processor()
    processor.bot.send_document.side_effect = [
        BadRequest("failed to get HTTP URL content"),
        "__placeholder_message__",
    ]
    msg = build_remote_image_message()

    result = processor.slave_message_file(msg, 100, None, "__template__", "__reactions__")

    assert result == "__placeholder_message__"
    assert processor.bot.send_document.call_count == 2
    first_call, second_call = processor.bot.send_document.call_args_list
    assert first_call.args[1] == REMOTE_IMAGE_URL
    assert hasattr(second_call.args[1], "read")
    assert second_call.kwargs["filename"] == "remote-image-placeholder.png"
    assert second_call.kwargs["_send_mode"] == "blocking"


def test_reaction_target_prefers_primary_message_for_slave_origin_text():
    old_msg = SimpleNamespace(
        type=MsgType.Text,
        chat=SimpleNamespace(module_id="tests.mocks.slave"),
        deliver_to=SimpleNamespace(channel_id="blueset.telegram"),
    )
    old_msg_db = SimpleNamespace(
        master_msg_id="100.10",
        master_msg_id_alt="100.11",
    )

    effective = SlaveMessageProcessor._reaction_target_message_id(old_msg, old_msg_db)

    assert effective == "100.10"


def test_reaction_target_prefers_alt_message_for_telegram_origin_text():
    old_msg = SimpleNamespace(
        type=MsgType.Text,
        chat=SimpleNamespace(module_id="tests.mocks.slave"),
        deliver_to=SimpleNamespace(channel_id="tests.mocks.slave"),
    )
    old_msg_db = SimpleNamespace(
        master_msg_id="100.10",
        master_msg_id_alt="100.11",
    )

    effective = SlaveMessageProcessor._reaction_target_message_id(old_msg, old_msg_db)

    assert effective == "100.11"


def test_update_reactions_waits_for_queued_database_log():
    processor = Mock(spec=SlaveMessageProcessor)
    processor.bot = SimpleNamespace(live_aggregation=idle_live_aggregation())
    processor.REACTION_DB_WAIT_TIMEOUT = 1.0
    processor.REACTION_DB_WAIT_INTERVAL = 0.01
    processor.chat_manager = Mock()
    processor.dispatch_message = Mock()
    processor.get_slave_msg_dest = Mock(return_value=("__template__", (100, None)))
    processor.logger = Mock()
    processor._reaction_target_message_id = SlaveMessageProcessor._reaction_target_message_id

    old_msg = SimpleNamespace(
        type=MsgType.Text,
        reactions={},
        vendor_specific=None,
        chat=SimpleNamespace(module_id="tests.mocks.slave"),
        deliver_to=SimpleNamespace(channel_id="blueset.telegram"),
    )
    old_msg_db = SimpleNamespace(
        master_msg_id="100.10",
        master_msg_id_alt=None,
        sender_bot_id=None,
        build_etm_msg=Mock(return_value=old_msg),
    )
    processor.db = Mock()
    processor.db.get_msg_log.side_effect = [None, old_msg_db]

    status = SimpleNamespace(
        chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat__"),
        msg_id="__msg_id_reaction__",
        reactions={"R0": [object()]},
    )

    SlaveMessageProcessor.update_reactions(processor, status)

    assert processor.db.get_msg_log.call_count == 2
    assert old_msg.reactions == status.reactions
    processor.dispatch_message.assert_called_once_with(old_msg, "__template__", (100, 10), 100, None)
    processor.logger.error.assert_not_called()


def test_first_telegram_origin_reaction_replies_to_user_message():
    processor = Mock(spec=SlaveMessageProcessor)
    processor.bot = SimpleNamespace(live_aggregation=idle_live_aggregation())
    processor.REACTION_DB_WAIT_TIMEOUT = 0
    processor.chat_manager = Mock()
    processor.dispatch_message = Mock()
    processor.get_slave_msg_dest = Mock(return_value=("__template__", (100, None)))
    processor.logger = Mock()
    processor._reaction_target_message_id = SlaveMessageProcessor._reaction_target_message_id
    old_msg = SimpleNamespace(
        type=MsgType.Text,
        reactions={},
        vendor_specific=None,
        chat=SimpleNamespace(module_id="tests.mocks.slave"),
        deliver_to=SimpleNamespace(channel_id="tests.mocks.slave"),
    )
    old_msg_db = SimpleNamespace(
        master_msg_id="100.10",
        master_msg_id_alt=None,
        sender_bot_id=None,
        build_etm_msg=Mock(return_value=old_msg),
    )
    processor.db = Mock()
    processor.db.get_msg_log.return_value = old_msg_db
    status = SimpleNamespace(
        chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat__"),
        msg_id="__msg_id_reaction__",
        reactions={"R0": [object()]},
    )

    SlaveMessageProcessor.update_reactions(processor, status)

    processor.dispatch_message.assert_called_once_with(
        old_msg,
        "__template__",
        None,
        100,
        None,
        database_old_msg_id=(100, 10),
        target_msg_id_override=10,
    )
    assert old_msg.vendor_specific["_force_send_mode"] == "blocking"


def test_telegram_origin_reaction_updates_and_retraction_edit_bot_alternate():
    processor = Mock(spec=SlaveMessageProcessor)
    processor.bot = SimpleNamespace(live_aggregation=idle_live_aggregation())
    processor.REACTION_DB_WAIT_TIMEOUT = 0
    processor.chat_manager = Mock()
    processor.dispatch_message = Mock()
    processor.get_slave_msg_dest = Mock(return_value=("__template__", (100, None)))
    processor.logger = Mock()
    processor._reaction_target_message_id = SlaveMessageProcessor._reaction_target_message_id
    old_msg = SimpleNamespace(
        type=MsgType.Text,
        reactions={},
        vendor_specific=None,
        chat=SimpleNamespace(module_id="tests.mocks.slave"),
        deliver_to=SimpleNamespace(channel_id="tests.mocks.slave"),
    )
    old_msg_db = SimpleNamespace(
        master_msg_id="100.10",
        master_msg_id_alt="100.11",
        sender_bot_id=None,
        build_etm_msg=Mock(return_value=old_msg),
    )
    processor.db = Mock()
    processor.db.get_msg_log.return_value = old_msg_db

    for reactions in ({"R0": [object()]}, {}):
        status = SimpleNamespace(
            chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat__"),
            msg_id="__msg_id_reaction__",
            reactions=reactions,
        )
        SlaveMessageProcessor.update_reactions(processor, status)

    expected = [
        ((old_msg, "__template__", (100, 11), 100, None), {}),
        ((old_msg, "__template__", (100, 11), 100, None), {}),
    ]
    assert [(call.args, call.kwargs) for call in processor.dispatch_message.call_args_list] == expected
    assert old_msg.reactions == {}


def test_restarted_reactions_route_edits_to_persisted_auxiliary_sender():
    cases = (
        ("tests.mocks.slave", "100.11", 11),
        ("blueset.telegram", "100.11", 10),
    )

    for delivered_to, alternate_id, expected_message_id in cases:
        processor = build_slave_message_processor()
        processor.REACTION_DB_WAIT_TIMEOUT = 0
        processor.chat_manager = Mock()
        processor.get_slave_msg_dest = Mock(return_value=("__template__", (100, None)))
        processor.html_substitutions = Mock(return_value="message")
        old_msg = SimpleNamespace(
            uid=MessageID("__msg_id_reaction__"),
            type=MsgType.Text,
            reactions={},
            vendor_specific=None,
            chat=SimpleNamespace(module_id="tests.mocks.slave"),
            deliver_to=SimpleNamespace(channel_id=delivered_to),
        )
        old_msg_db = SimpleNamespace(
            master_msg_id="100.10",
            master_msg_id_alt=alternate_id,
            sender_bot_id="777",
            build_etm_msg=Mock(return_value=old_msg),
        )
        processor.db = Mock()
        processor.db.get_msg_log.return_value = old_msg_db

        def edit_reaction(msg, template, old_msg_id, destination, thread_id):
            return processor.slave_message_text(
                msg, destination, thread_id, template, "__reactions__", old_msg_id=old_msg_id,
            )

        processor.dispatch_message = Mock(side_effect=edit_reaction)
        status = SimpleNamespace(
            chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat__"),
            msg_id="__msg_id_reaction__",
            reactions={"R0": [object()]},
        )

        SlaveMessageProcessor.update_reactions(processor, status)

        old_msg_db.build_etm_msg.assert_called_once_with(chat_manager=processor.chat_manager)
        processor.bot.edit_message_text.assert_called_once_with(
            chat_id=100,
            message_id=expected_message_id,
            text="message",
            prefix="__template__",
            suffix="__reactions__",
            parse_mode="HTML",
            reply_markup=None,
            _sender_bot_id="777",
        )


def build_reaction_failure_processor(error):
    processor = Mock(spec=SlaveMessageProcessor)
    processor.bot = SimpleNamespace(live_aggregation=idle_live_aggregation())
    processor.REACTION_DB_WAIT_TIMEOUT = 0
    processor.chat_manager = Mock()
    processor.get_slave_msg_dest = Mock(return_value=("__template__", (100, None)))
    processor.logger = Mock()
    processor._reaction_target_message_id = SlaveMessageProcessor._reaction_target_message_id
    processor._reaction_edit_target_missing = SlaveMessageProcessor._reaction_edit_target_missing
    old_msg = SimpleNamespace(
        type=MsgType.Text,
        reactions={},
        vendor_specific=None,
        chat=SimpleNamespace(module_id="tests.mocks.slave"),
        deliver_to=SimpleNamespace(channel_id="tests.mocks.slave"),
    )
    old_msg_db = SimpleNamespace(
        master_msg_id="100.10",
        master_msg_id_alt="100.11",
        sender_bot_id="777",
        build_etm_msg=Mock(return_value=old_msg),
    )
    processor.db = Mock()
    processor.db.get_msg_log.return_value = old_msg_db
    processor.dispatch_message = Mock(side_effect=error)
    status = SimpleNamespace(
        chat=SimpleNamespace(module_id="tests.mocks.slave", uid="__chat__"),
        msg_id="__msg_id_reaction__",
        reactions={"R0": [object()]},
    )
    return processor, old_msg, old_msg_db, status


def test_missing_reaction_alternate_creates_one_replacement_reply():
    processor, old_msg, old_msg_db, status = build_reaction_failure_processor(
        BadRequest("Message to edit not found")
    )
    processor.dispatch_message.side_effect = [BadRequest("Message to edit not found"), None]

    SlaveMessageProcessor.update_reactions(processor, status)

    assert processor.dispatch_message.call_args_list[0].args[2] == (100, 11)
    assert processor.dispatch_message.call_args_list[1].args == (
        old_msg, "__template__", None, 100, None,
    )
    assert processor.dispatch_message.call_args_list[1].kwargs == {
        "database_old_msg_id": (100, 11),
        "target_msg_id_override": 10,
    }
    assert old_msg.vendor_specific == {"_sender_bot_id": "777", "_force_send_mode": "blocking"}
    assert (old_msg_db.master_msg_id, old_msg_db.master_msg_id_alt) == ("100.10", "100.11")


def test_nonrecoverable_reaction_edit_failures_do_not_create_reply():
    errors = (
        BadRequest("Not enough rights to edit this message"),
        BadRequest("Can't parse entities"),
        BadRequest("Bot is not a member of the supergroup chat"),
        RetryAfter(1),
        NetworkError("transport failed"),
        TelegramError("other edit failure"),
    )

    for error in errors:
        processor, _old_msg, old_msg_db, status = build_reaction_failure_processor(error)
        with pytest.raises(type(error)):
            SlaveMessageProcessor.update_reactions(processor, status)

        assert processor.dispatch_message.call_count == 1
        assert (old_msg_db.master_msg_id, old_msg_db.master_msg_id_alt) == ("100.10", "100.11")


def test_first_reaction_db_failure_retries_reply_without_editing_user_message():
    processor, _old_msg, old_msg_db, status = build_reaction_failure_processor(TelegramError("unused"))
    old_msg_db.master_msg_id_alt = None
    old_msg_db.sender_bot_id = None

    def dispatch_after_failed_write(*args, **kwargs):
        if processor.dispatch_message.call_count == 2:
            old_msg_db.master_msg_id_alt = "100.12"
            old_msg_db.sender_bot_id = "888"

    processor.dispatch_message = Mock(side_effect=dispatch_after_failed_write)
    for reactions in ({"R0": [object()]}, {"R1": [object()]}, {"R2": [object()]}):
        status.reactions = reactions
        SlaveMessageProcessor.update_reactions(processor, status)

    old_ids = [call.args[2] for call in processor.dispatch_message.call_args_list]
    assert old_ids == [None, None, (100, 12)]
    assert (100, 10) not in old_ids
    assert processor.dispatch_message.call_args_list[0].kwargs["database_old_msg_id"] == (100, 10)
    assert processor.dispatch_message.call_args_list[1].kwargs["database_old_msg_id"] == (100, 10)


def test_replacement_db_failure_retries_deleted_alternate_then_edits_replacement():
    processor, _old_msg, old_msg_db, status = build_reaction_failure_processor(
        BadRequest("Message to edit not found")
    )
    replacement_replies = 0

    def dispatch_after_failed_replacement(_msg, _template, old_msg_id, _destination, _thread_id, **_kwargs):
        nonlocal replacement_replies
        if old_msg_id == (100, 11):
            raise BadRequest("Message to edit not found")
        if old_msg_id is None:
            replacement_replies += 1
            if replacement_replies == 2:
                old_msg_db.master_msg_id_alt = "100.13"
                old_msg_db.sender_bot_id = "999"

    processor.dispatch_message = Mock(side_effect=dispatch_after_failed_replacement)
    for reactions in ({"R0": [object()]}, {"R1": [object()]}, {"R2": [object()]}):
        status.reactions = reactions
        SlaveMessageProcessor.update_reactions(processor, status)

    old_ids = [call.args[2] for call in processor.dispatch_message.call_args_list]
    assert old_ids == [(100, 11), None, (100, 11), None, (100, 13)]
    assert (100, 10) not in old_ids
    replacement_calls = [call for call in processor.dispatch_message.call_args_list if call.args[2] is None]
    assert [call.kwargs["database_old_msg_id"] for call in replacement_calls] == [(100, 11), (100, 11)]
    assert [call.kwargs["target_msg_id_override"] for call in replacement_calls] == [10, 10]


@pytest.mark.parametrize(
    ("method_name", "message_type"),
    (
        ("slave_message_image", MsgType.Image),
        ("slave_message_animation", MsgType.Animation),
        ("slave_message_sticker", MsgType.Sticker),
        ("slave_message_file", MsgType.File),
        ("slave_message_voice", MsgType.Voice),
        ("slave_message_video", MsgType.Video),
    ),
)
def test_all_oversize_branches_use_one_sync_quoted_reply(method_name, message_type):
    processor = build_slave_message_processor()
    processor.check_file_size = Mock(return_value="__file_too_large__")
    processor.html_substitutions = Mock(return_value="__text__")
    processor.build_chat_info_inline_keyboard = Mock(return_value=None)
    processor._cleanup_pending_local_api_files = Mock()
    placeholder = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        message_id=501,
        message_thread_id=77,
        reply_text=AsyncMock(),
    )
    processor.bot.send_message.side_effect = [placeholder, SimpleNamespace(message_id=502)]
    file = BytesIO(b"oversize")
    msg = SimpleNamespace(
        uid=MessageID("__oversize__"),
        type=message_type,
        path=None,
        mime="application/octet-stream",
        text="__text__",
        file=file,
        filename="oversize.bin",
        edit_media=False,
        vendor_specific={},
    )

    result = getattr(processor, method_name)(
        msg,
        100,
        77,
        "__template__",
        "__reactions__",
        target_msg_id=42,
    )

    assert result is placeholder
    assert processor.bot.send_message.call_count == 2
    reply_call = processor.bot.send_message.call_args_list[1]
    assert reply_call.args == (100,)
    assert reply_call.kwargs == {
        "text": "__file_too_large__",
        "message_thread_id": 77,
        "reply_to_message_id": 501,
    }
    placeholder.reply_text.assert_not_called()
    assert file.closed
