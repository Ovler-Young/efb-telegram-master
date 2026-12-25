import asyncio
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pytest
from ehforwarderbot import coordinator
from ehforwarderbot.constants import MsgType

from efb_telegram_master import utils as etm_utils
from efb_telegram_master.db import MsgLog

from .test_backfill_history import _ensure_users_in_group, _require_aux_membership
from .test_relink_history_media import wait_logged
from .utils import link_chats

pytestmark = pytest.mark.asyncio


@pytest.fixture(scope="module")
def poll_bot(channel_with_auxiliary_bots, poll_bot_factory):
    poll_bot_factory.start(channel_with_auxiliary_bots)
    yield channel_with_auxiliary_bots.bot_manager
    poll_bot_factory.stop(channel_with_auxiliary_bots)


@pytest.fixture(scope="function")
async def helper(helper_wrap, slave_with_auxiliary_bots):
    helper_wrap.clear_queue()
    assert helper_wrap.queue.empty()
    slave_with_auxiliary_bots.clear_messages()
    assert slave_with_auxiliary_bots.messages.empty()
    slave_with_auxiliary_bots.clear_statuses()
    assert slave_with_auxiliary_bots.statuses.empty()
    yield helper_wrap


async def test_auxiliary_bot_pool_initializes(channel_with_auxiliary_bots, aux_bot_ids):
    pool = channel_with_auxiliary_bots.bot_manager.bot_pool
    assert pool is not None
    assert len(pool.bots) == len(aux_bot_ids)


@pytest.mark.xfail(strict=False, reason="Depends on live Telegram throttling characteristics")
async def test_auxiliary_bot_sender_id_can_be_recorded(channel_with_auxiliary_bots, slave_with_auxiliary_bots):
    chat = slave_with_auxiliary_bots.chat_with_alias

    with patch.object(channel_with_auxiliary_bots.bot_manager, "_calculate_rate_limit_delay", return_value=(1.0, 0, 0)):
        slave_with_auxiliary_bots.send_text_message(chat, chat.other)

    recent = channel_with_auxiliary_bots.db.get_last_message(chat.channel_id + "." + chat.uid)
    assert recent is not None
    assert recent.sender_bot_id is not None


async def test_media_edit_in_place_reaches_an_auxiliary_bot_message_logged_without_a_sender(
        helper, client, channel_with_auxiliary_bots, slave_with_auxiliary_bots, bot_group, aux_bot_ids):
    channel, slave = channel_with_auxiliary_bots, slave_with_auxiliary_bots
    await _ensure_users_in_group(client, bot_group, aux_bot_ids)
    members, statuses = await _require_aux_membership(channel, bot_group)
    if not members:
        pytest.skip(f"No auxiliary bot is a member of the test group; probes={statuses}")
    aux_id = int(members[0])
    chat = slave.chat_with_alias
    source = etm_utils.chat_id_to_str(chat=chat)
    channel.bot_manager.bot_pool.on_bots_joined_chat([aux_id], bot_group)
    channel.bot_manager.bot_pool.record_successful_auxiliary_send(source, aux_id)

    with link_chats(channel, (chat,), bot_group):
        sent = await asyncio.to_thread(slave.send_file_like_message, MsgType.Image,
                                       Path("tests/mocks/image.png"), "image/png", chat, chat.other)
        log = await wait_logged(channel, source, sent)
    message_id = etm_utils.message_id_str_to_id(log.master_msg_id)[1]
    before = await client.get_messages(bot_group, ids=message_id)
    assert before.sender_id == aux_id
    MsgLog.update(sender_bot_id=None).where(MsgLog.master_msg_id == log.master_msg_id).execute()

    path = Path("tests/mocks/image_1.png")
    sent.edit, sent.edit_media = True, True
    sent.file, sent.filename, sent.path = BytesIO(path.read_bytes()), path.name, path
    await asyncio.to_thread(coordinator.send_message, sent)

    after = await client.get_messages(bot_group, ids=message_id)
    assert after.photo.id != before.photo.id
    logs = channel.db.get_source_message_logs(source, sent.uid)
    assert [(row.master_msg_id, row.sender_bot_id) for row in logs] == [(log.master_msg_id, str(aux_id))]


@pytest.mark.parametrize("target_by_auxiliary", [True, False], ids=["auxiliary-target", "main-target"])
async def test_a_photo_reply_is_sent_by_the_bot_that_posted_its_target(
        helper, client, bot_id, channel_with_auxiliary_bots, slave_with_auxiliary_bots, bot_group, aux_bot_ids,
        target_by_auxiliary):
    channel, slave = channel_with_auxiliary_bots, slave_with_auxiliary_bots
    await _ensure_users_in_group(client, bot_group, aux_bot_ids)
    members, statuses = await _require_aux_membership(channel, bot_group)
    if not members:
        pytest.skip(f"No auxiliary bot is a member of the test group; probes={statuses}")
    aux_id = int(members[0])
    chat = slave.chat_with_alias
    source = etm_utils.chat_id_to_str(chat=chat)
    pool = channel.bot_manager.bot_pool
    pool.on_bots_joined_chat([aux_id], bot_group)

    async def send(*, target=None, last_sender_auxiliary):
        pool.remove_failed_membership_affinity(source, aux_id)
        if last_sender_auxiliary:
            pool.record_successful_auxiliary_send(source, aux_id)
        sent = await asyncio.to_thread(slave.send_file_like_message, MsgType.Image,
                                       Path("tests/mocks/image.png"), "image/png", chat, chat.other, target)
        log = await wait_logged(channel, source, sent)
        return sent, await client.get_messages(bot_group, ids=etm_utils.message_id_str_to_id(log.master_msg_id)[1])

    with link_chats(channel, (chat,), bot_group):
        target, target_post = await send(last_sender_auxiliary=target_by_auxiliary)
        _, reply = await send(target=target, last_sender_auxiliary=not target_by_auxiliary)
        assert target_post.sender_id == reply.sender_id == (aux_id if target_by_auxiliary else bot_id)
        assert reply.reply_to_msg_id == target_post.id

        await client.delete_messages(bot_group, target_post.id)
        _, reply = await send(target=target, last_sender_auxiliary=not target_by_auxiliary)
        assert reply.photo and reply.reply_to_msg_id is None
    assert not channel.bot_manager._outbound_queue.has_queued_calls()
