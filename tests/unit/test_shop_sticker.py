import contextlib
import io
import itertools
import json
import math
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import peewee
import pytest
import requests
from ehforwarderbot.chat import PrivateChat
from PIL import Image
from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut

from efb_telegram_master import qq_sticker, shop_sticker
from efb_telegram_master.bot_manager import TelegramBotManager
from efb_telegram_master.bot_pool import BotPool
from efb_telegram_master.db import MsgLog
from efb_telegram_master.queued_log import MESSAGE_PART_VENDOR_KEY
from efb_telegram_master.shop_sticker import VENDOR_KEY, ShopStickerPacks
from tests.unit.test_live_aggregate import source
from tests.unit.test_live_aggregate_runtime import runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import (
    accept_media_edits,
    fill,
    processor,
    restart,
    send_picture,
)
from tests.unit.test_qq_sticker import (
    FakeStickerBot,
    finish,
    gif,
    mark_images,
    new_worker,
    send,
    send_text,
    stickers,  # noqa: F401
)
from tests.unit.test_sender_selection import Limiter, _auxiliary

PACK = "qq_shop_{}_by_etm_bot"
HELPER_PACK = "qq_shop_{}_by_helper_bot"


def picture(color, picture_format="PNG", mode="RGBA", side=30):
    out = io.BytesIO()
    Image.new(mode, (side, side), color).save(out, picture_format)
    return out.getvalue()


class ShopBot(FakeStickerBot):
    """One bot; it sees the sets of all ``others`` and writes only its own."""

    def __init__(self, username="etm_bot", others=None):
        super().__init__()
        self.username = username
        self.request = contextlib.nullcontext()
        self.titles = {}
        if others:
            self.sets, self.titles = others.sets, others.titles
        self.free = threading.Event()  # Telegram answers no creation before
        self.free.set()
        self.refused = b"no such file"
        self.add_errors = []
        self.deleted_at = -math.inf

    def _check(self, files):
        if any(self.refused == one.sticker.input_file_content for one in files):
            raise BadRequest("Sticker_video_long")

    async def create_new_sticker_set(self, user_id, name, title, stickers, sticker_type):  # noqa: F811
        assert name.endswith(f"_by_{self.username}") and self.free.wait(10)
        self._check(stickers)
        await super().create_new_sticker_set(user_id, name, title, stickers, sticker_type)
        self.titles[name] = title

    async def add_sticker_to_set(self, user_id, name, sticker):
        assert name.endswith(f"_by_{self.username}")
        self._check([sticker])
        if time.monotonic() - self.deleted_at < 0.05:  # a minute at Telegram
            raise BadRequest("Stickerset_invalid")
        if self.add_errors:
            raise self.add_errors.pop()
        await super().add_sticker_to_set(user_id, name, sticker)

    async def delete_sticker_set(self, name):
        assert name.endswith(f"_by_{self.username}")
        self._write("delete_sticker_set")
        del self.sets[name]
        self.deleted_at = time.monotonic()


@pytest.fixture
def shop(runtime, monkeypatch):  # noqa: F811
    """QQ's servers with series of three stickers ``<series>a``, ``<series>b`` and ``<series>c``."""
    db, made = runtime.channel.db, []
    qq = SimpleNamespace(bot=ShopBot(), db=db, silent=set(), gone=set(), sent={}, now=1000.0)
    qq.bots = {"etm_bot": qq.bot}

    def get(url, timeout, headers):
        qq.sent[url] = requests.Session().prepare_request(requests.Request("GET", url, headers)).headers
        name = url.split("/")[-1] if url.endswith(".json") else url.split("/")[-2]
        if name in qq.silent:
            raise requests.Timeout("no answer")
        if name in qq.gone:
            return SimpleNamespace(status_code=404)
        series = name.removesuffix("_android.json")
        content = picture("red") if series == name else json.dumps(
            {"name": f"Series {series}", "imgs": [{"id": series + letter} for letter in "abc"]}).encode()
        return SimpleNamespace(status_code=200, ok=True, content=content)

    def packs(*listed):
        made.append(ShopStickerPacks(db, qq.bots, 1, listed))
        return made[-1]

    def add_bot(username):
        qq.bots[username] = ShopBot(username, qq.bot)
        return qq.bots[username]

    qq.packs, qq.add_bot = packs, add_bot
    qq.saved = lambda *ids: [row and row.file_id for row in map(db.get_qq_sticker, ids)]
    monkeypatch.setattr(shop_sticker.requests, "get", get)
    monkeypatch.setattr(shop_sticker, "time", SimpleNamespace(monotonic=lambda: qq.now))
    monkeypatch.setattr(shop_sticker, "SETTLE_SECONDS", 0)
    yield qq
    for one in made:
        one.stop()


def wait_until(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_a_new_series_becomes_one_pack_and_its_stickers_are_sent_from_it(stickers, shop, monkeypatch):  # noqa: F811
    channel = stickers.manager.channel
    channel.flag.config["text_aggregation"] = False
    channel.shop_sticker_packs = packs = shop.packs()
    mark_images(monkeypatch, **{VENDOR_KEY: {"series": "12", "sticker": "12b"}})
    for uid in ("first", "second", "third"):
        send(stickers, (uid, "Alice", "A.png"))
    assert stickers.sent == ["upload", "upload", "qq_stickers_by_etm_bot-0"]
    assert list(packs._wanted) == ["12"]
    packs.start()
    wait_until(lambda: not packs._wanted)
    assert shop.bot.calls.count("create_new_sticker_set") == 1
    assert shop.bot.titles == {PACK.format(12): "Series 12"}
    assert shop.saved("12a", "12b", "12c") == [f"{PACK.format(12)}-{index}" for index in range(3)]
    send(stickers, ("fourth", "Alice", "A.png"))
    assert stickers.sent[3:] == [f"{PACK.format(12)}-1"]
    packs.request("12")
    assert not packs._wanted and not shop.packs("12")._wanted
    assert new_worker(stickers.manager, stickers.bot)._set_index == 1


def test_a_series_with_a_saved_pack_of_another_bot_gets_no_second_one(stickers, shop, monkeypatch):  # noqa: F811
    channel, other = stickers.manager.channel, "qq_shop_206879_by_other_bot"
    channel.flag.config["text_aggregation"] = False
    channel.db.add_shop_stickers({"206879b": "saved-file"}, other)
    channel.shop_sticker_packs = packs = shop.packs("206879", "20687")
    mark_images(monkeypatch, **{VENDOR_KEY: {"series": "206879", "sticker": "206879b"}})
    send(stickers, ("first", "Alice", "A.png"))
    assert stickers.sent == ["saved-file"]
    packs.start()
    wait_until(lambda: not packs._wanted)
    assert list(shop.bot.titles) == [PACK.format(20687)]
    row = shop.db.get_qq_sticker("206879b")
    assert (row.file_id, row.sticker_set_name) == ("saved-file", other)


def test_no_pack_is_made_again_for_a_series_with_saved_stickers(shop):
    for series in range(45):
        shop.db.add_shop_stickers({f"{series}a": f"file-{series}"}, PACK.format(series))
    helper, packs = shop.add_bot("helper_bot"), shop.packs(*range(45))
    for series in range(45):
        packs.request(str(series))
    packs.request("45")
    packs.start()
    wait_until(lambda: not packs._wanted)
    assert list(shop.bot.titles) == [PACK.format(45)] and not helper.calls


def test_another_bot_makes_the_pack_that_telegram_refuses_the_main_bot_and_still_sends_messages(
        stickers, shop, monkeypatch):  # noqa: F811
    manager, channel = stickers.manager, stickers.manager.channel
    channel.flag.config["text_aggregation"] = False
    helper = shop.add_bot("helper_bot")
    auxiliary = _auxiliary(10)
    auxiliary.bot = manager.transport
    manager.bot_pool, manager._rate_limiter = BotPool([auxiliary], manager), Limiter()
    manager.select_sender = lambda row, now: TelegramBotManager.select_sender(manager, row, now)
    manager._bot_chat_disabled_until[None, -100] = math.inf  # so that messages go out by the other bot
    channel.shop_sticker_packs = packs = shop.packs()
    shop.bot.errors.append(RetryAfter(18878))
    helper.free.clear()
    packs.start()
    mark_images(monkeypatch, **{VENDOR_KEY: {"series": "12", "sticker": "12b"}})
    send(stickers, ("first", "Alice", "A.png"))
    wait_until(lambda: packs._maker == "helper_bot")
    send_text(stickers, "during the call")
    assert finish(stickers) == ["send_sticker", "send_message"]
    assert [row.sender_bot_id for row in MsgLog.select()] == ["10", "10"]
    helper.free.set()
    wait_until(lambda: not packs._wanted)  # the clock stands still
    assert shop.bot.titles == {HELPER_PACK.format(12): "Series 12"}
    rows = [shop.db.get_qq_sticker(sticker) for sticker in ("12a", "12b", "12c")]
    assert [(row.file_id, row.sticker_set_name) for row in rows] == [
        (f"{HELPER_PACK.format(12)}-{index}", HELPER_PACK.format(12)) for index in range(3)]
    send(stickers, ("second", "Alice", "A.png"))
    assert stickers.sent == ["upload", f"{HELPER_PACK.format(12)}-1"]

    packs.request("34")  # the main bot still has to wait and is not asked
    wait_until(lambda: not packs._wanted)
    shop.now += 18878
    packs.request("56")
    wait_until(lambda: not packs._wanted)
    assert list(shop.bot.titles) == [HELPER_PACK.format(12), HELPER_PACK.format(34), PACK.format(56)]
    assert shop.bot.calls.count("create_new_sticker_set") == 2


def test_a_failed_read_does_not_shorten_the_wait_of_a_refused_bot(shop, monkeypatch):
    shop.add_bot("helper_bot")
    shop.bot.errors.append(RetryAfter(18878))
    packs = shop.packs("12")
    packs.start()
    wait_until(lambda: not packs._wanted)
    with monkeypatch.context() as patch:
        patch.setattr(shop.bot, "get_sticker_set", AsyncMock(side_effect=TimedOut()))
        packs.request("34")
        wait_until(lambda: packs._wanted["34"])
    shop.now += qq_sticker.SET_RETRY_SECONDS
    packs.request("34")
    wait_until(lambda: not packs._wanted)
    assert list(shop.bot.titles) == [HELPER_PACK.format(12), HELPER_PACK.format(34)]
    assert shop.bot.calls.count("create_new_sticker_set") == 1


def test_the_pack_comes_after_the_shortest_wait_if_telegram_refuses_every_bot(shop, monkeypatch):
    monkeypatch.setattr(shop_sticker, "time", time)
    helper, third = shop.add_bot("helper_bot"), shop.add_bot("third_bot")
    for bot, wait in ((shop.bot, 800), (helper, 1), (third, 900)):
        bot.errors.append(RetryAfter(wait))
    packs = shop.packs("12")
    started_at = time.monotonic()
    packs.start()
    wait_until(lambda: not packs._wanted)
    assert time.monotonic() - started_at >= 1
    assert list(shop.bot.titles) == [HELPER_PACK.format(12)]
    assert [bot.calls.count("create_new_sticker_set") for bot in (shop.bot, helper, third)] == [1, 2, 1]


@pytest.mark.parametrize("error", [
    BadRequest("Peer_id_invalid"), BadRequest("User not found"), Forbidden("bot was blocked by the user")])
def test_a_bot_that_cannot_make_packs_for_the_owner_is_asked_once(shop, error):
    shop.bot.errors.append(RetryAfter(800))
    unable = shop.add_bot("helper_bot")
    shop.add_bot("third_bot")
    unable.errors.append(error)
    packs = shop.packs("12", "34")
    packs.start()
    wait_until(lambda: not packs._wanted)
    assert list(shop.bot.titles) == ["qq_shop_12_by_third_bot", "qq_shop_34_by_third_bot"]
    assert unable.calls == ["create_new_sticker_set"] and packs._paused_until["helper_bot"] == math.inf


def test_no_other_bot_makes_a_pack_that_may_be_there_after_a_lost_answer(shop):
    helper, packs = shop.add_bot("helper_bot"), shop.packs("12")
    shop.bot.errors.append(TimedOut())
    packs.start()
    wait_until(lambda: packs._wanted["12"])
    shop.bot.sets[PACK.format(12)] = ["made-0", "made-1", "made-2"]
    shop.now += qq_sticker.SET_RETRY_SECONDS
    packs.request("12")
    wait_until(lambda: not packs._wanted)
    assert shop.saved("12a", "12b", "12c") == ["made-0", "made-1", "made-2"] and not helper.calls


@pytest.mark.parametrize("complete", [True, False])
def test_a_pack_that_another_bot_began_before_a_restart_is_finished_by_it(shop, monkeypatch, complete):
    monkeypatch.setattr(shop_sticker, "DELETION_SECONDS", 0.1)
    helper = shop.add_bot("helper_bot")
    shop.bot.sets[HELPER_PACK.format(12)] = ["begun-0", "begun-1", "begun-2"][:3 if complete else 1]
    packs = shop.packs("12")
    packs.start()
    wait_until(lambda: not packs._wanted)
    assert list(shop.bot.sets) == [HELPER_PACK.format(12)]
    assert set(shop.bot.calls) == {"get_sticker_set"} and helper.calls.count("create_new_sticker_set") == (not complete)
    assert shop.saved("12c") == ["begun-2" if complete else f"{HELPER_PACK.format(12)}-2"]


def send_name(stickers, uid, adapt=lambda message: None, **vendor_specific):  # noqa: F811
    """A shop sticker without its picture."""
    message = source(uid, "[Hello]")
    message.chat.members.append(message.author)
    message.vendor_specific = {VENDOR_KEY: {"series": "12", "sticker": "12b"}, **vendor_specific}
    adapt(message)
    stickers.handler.send_message(message)


@pytest.mark.parametrize("aggregation, part", [(True, False), (False, False), (False, True)])
def test_the_name_of_a_saved_sticker_is_sent_as_the_sticker_alone(stickers, aggregation, part):  # noqa: F811
    manager = stickers.manager
    manager.channel.flag.config["text_aggregation"] = aggregation
    manager.channel.db.add_shop_stickers({"12b": "saved-file"}, PACK.format(12))
    for _ in range(2):  # delivered a second time, it is not sent again
        for number, uid in enumerate(("before", "sticker", "after"), 1):
            place = {MESSAGE_PART_VENDOR_KEY: {"id": "m", "number": number, "total": 3}} if part else {}
            (send_name if uid == "sticker" else send_text)(stickers, uid, **place)
        assert finish(stickers)[-1] == "send_sticker" and stickers.sent == ["saved-file"]  # no message waits for it
    *text_calls, sticker_call = manager.transport.calls
    markup = sticker_call[3]["reply_markup"]
    assert [[button.text for button in row] for row in markup.inline_keyboard] == [["Alice:"]]
    texts = "".join(call[2] for call in text_calls)
    assert "before" in texts and "after" in texts and "[Hello]" not in texts
    log = MsgLog.get(MsgLog.slave_message_id == "sticker")
    assert (log.media_type, log.file_id, log.text) == ("VideoSticker", "saved-file", "[Hello]")


def test_the_name_is_sent_if_telegram_refuses_the_saved_sticker(stickers):  # noqa: F811
    stickers.manager.channel.db.add_shop_stickers({"12b": "saved-file"}, PACK.format(12))
    stickers.errors.append(BadRequest("Wrong file identifier/http url specified"))
    send_name(stickers, "refused")
    assert finish(stickers) == ["send_sticker", "send_message"]
    assert stickers.manager.transport.calls[1][2] == "Alice:\n[Hello]"
    assert [(row.slave_message_id, row.media_type) for row in MsgLog.select()] == [("refused", "Text")]


@pytest.mark.parametrize("sticker, vendor_specific", [
    ("another", {}), ("12b", {"qq_image_url": "https://example.com/raw300.gif"})], ids=["not saved", "picture missing"])
def test_the_name_of_any_other_sticker_stays_a_text(stickers, shop, sticker, vendor_specific):  # noqa: F811
    stickers.manager.channel.db.add_shop_stickers({sticker: "saved-file"}, PACK.format(12))
    stickers.manager.channel.shop_sticker_packs = packs = shop.packs()
    send_name(stickers, "name", **vendor_specific)
    assert finish(stickers) == ["send_message"]
    assert not packs._wanted  # the series has its pack


@pytest.mark.parametrize("aggregation", [True, False])
def test_a_name_asks_once_for_the_pack_of_its_series(stickers, aggregation):  # noqa: F811
    manager, asked = stickers.manager, []
    manager.channel.flag.config["text_aggregation"] = aggregation
    manager.channel.shop_sticker_packs = SimpleNamespace(request=asked.append)
    accept_media_edits(manager)
    send_name(stickers, "name", qq_image_url="https://example.com/raw300.gif")
    send_name(stickers, "forwarded", **{VENDOR_KEY: {"series": "34", "sticker": "34a"},
                                        MESSAGE_PART_VENDOR_KEY: {"id": "m", "number": 1, "total": 1}})
    send_text(stickers, "ordinary")
    calls = finish(stickers)
    assert set(calls) == {"send_message"} and manager.transport.calls[0][2].endswith("[Hello]")
    fill(stickers.handler, "name")  # the picture, found later
    assert finish(stickers) == [*calls, "edit_message_media"]
    assert asked == ["12"]


@pytest.mark.parametrize("aggregation", [True, False])
@pytest.mark.parametrize("first, again", [
    ("picture", "name"), ("picture", "name and address"), ("name and address", "picture"), ("name", "name")])
def test_a_sticker_that_comes_again_in_another_form_is_sent_once(
        stickers, make_queue, first, again, aggregation):  # noqa: F811
    manager = stickers.manager
    manager.channel.flag.config["text_aggregation"] = aggregation
    manager.channel.shop_sticker_packs = SimpleNamespace(request=lambda series: None)

    def calls_after(uid, form, sticker="12b"):
        shop = {VENDOR_KEY: {"series": "12", "sticker": sticker}}
        if form == "picture":
            send_picture(manager, stickers.handler, uid, vendor_specific={qq_sticker.VENDOR_KEY: True, **shop})
        else:
            address = {"qq_image_url": "https://example.com/raw300.gif"} if form == "name and address" else {}
            send_name(stickers, uid, **shop, **address)
        return len(finish(stickers))

    assert calls_after("sticker", first) == 1
    manager.channel.db.add_shop_stickers({"12b": "saved-file"}, PACK.format(12))
    restart(manager, make_queue)
    stickers.handler = processor(manager)
    assert calls_after("sticker", again) == 1
    assert calls_after("the same one sent again", again) == 2
    assert calls_after("another one", again, "12c") == 3


@pytest.mark.parametrize("aggregation", [True, False])
def test_a_name_that_came_twice_is_still_edited_and_gets_its_picture(stickers, aggregation):  # noqa: F811
    manager = stickers.manager
    manager.channel.flag.config["text_aggregation"] = aggregation
    manager.channel.shop_sticker_packs = SimpleNamespace(request=lambda series: None)
    manager.edit_message_text = manager.transport.edit_message_text
    accept_media_edits(manager)
    for _ in range(2):
        send_name(stickers, "name", qq_image_url="https://example.com/raw300.gif")
        assert finish(stickers) == ["send_message"]

    def edited(message):
        message.edit, message.text = True, "[Goodbye]"

    send_name(stickers, "name", edited)
    assert finish(stickers) == ["send_message", "edit_message_text"]
    assert manager.transport.calls[1][2].endswith("[Goodbye]")
    fill(stickers.handler, "name")
    assert finish(stickers) == ["send_message", "edit_message_text", "edit_message_media"]


@pytest.mark.parametrize("author", ["self", "other"])
def test_a_sticker_with_the_id_of_an_older_private_message_is_sent(stickers, author):  # noqa: F811
    def private(message):
        message.chat = PrivateChat(module_id="tests.source", uid="alice", name="Alice", with_self=True)
        message.author = getattr(message.chat, author)

    def older(message):
        private(message)
        message.text, message.vendor_specific = "an older message", {}

    stickers.manager.channel.flag.config["text_aggregation"] = False
    stickers.manager.channel.db.add_shop_stickers({"12b": "saved-file"}, PACK.format(12))
    send_name(stickers, "same ID", older)
    assert finish(stickers) == ["send_message"]
    send_name(stickers, "same ID", private)
    assert finish(stickers) == ["send_message", "send_sticker"]


def test_a_pack_that_a_restart_left_unsaved_is_taken_over(shop, monkeypatch):
    monkeypatch.setattr(shop_sticker, "SETTLE_SECONDS", 60)
    first = shop.packs("12")
    first.start()
    wait_until(lambda: shop.bot.calls[-2:] == ["create_new_sticker_set", "get_sticker_set"])
    stopped_at = time.monotonic()
    first.stop()
    assert time.monotonic() - stopped_at < 5 and not first._thread.is_alive()
    assert shop.saved("12a") == [None]
    monkeypatch.setattr(shop_sticker, "SETTLE_SECONDS", 0)
    second = shop.packs("12")
    second.start()
    wait_until(lambda: not second._wanted)
    assert shop.bot.calls.count("create_new_sticker_set") == 1
    assert shop.saved("12c") == [f"{PACK.format(12)}-2"]


def test_a_wait_from_telegram_pauses_the_packs_and_nothing_else(stickers, shop, monkeypatch):  # noqa: F811
    stickers.manager.channel.flag.config["text_aggregation"] = False
    mark_images(monkeypatch)
    shop.bot.errors.append(RetryAfter(800))
    packs = shop.packs("12")
    packs.start()
    wait_until(lambda: packs._wanted["12"] == 1800)
    for uid in ("first", "second", "third"):
        send(stickers, (uid, "Alice", "A.png"))
    assert stickers.sent[-1] == "qq_stickers_by_etm_bot-0"
    shop.now += 799
    packs.request("34")
    time.sleep(0.1)
    assert not shop.bot.sets
    shop.now += 1
    packs.request("34")
    wait_until(lambda: not packs._wanted)
    assert set(shop.bot.titles.values()) == {"Series 12", "Series 34"}


def test_only_a_sticker_that_qq_does_not_have_is_left_out(shop, caplog):
    shop.gone.add("12a")
    shop.silent.add("12b")
    packs = shop.packs("12")
    packs.start()
    wait_until(lambda: packs._wanted["12"])
    assert not shop.bot.calls
    shop.silent.clear()
    shop.now += qq_sticker.SET_RETRY_SECONDS
    packs.request("12")
    wait_until(lambda: not packs._wanted)
    assert shop.saved("12a", "12b", "12c") == [None, f"{PACK.format(12)}-0", f"{PACK.format(12)}-1"]
    assert "2 stickers of QQ shop series 12 (Series 12); missing: {'12a': 'QQ has no picture'}" in caplog.text


def test_qq_is_asked_with_the_headers_of_a_browser(shop):
    packs = shop.packs("12")
    packs.start()
    wait_until(lambda: not packs._wanted)
    assert {url.rpartition("/")[2] for url in shop.sent} == {"12_android.json", "raw300.gif", "300x300.png"}
    for headers in shop.sent.values():
        assert shop_sticker.BROWSER_HEADERS.items() <= headers.items() and headers["Accept"] == "*/*"


def test_packs_are_made_without_a_pause_and_a_newly_seen_series_goes_before_the_listed_ones(shop):
    packs = shop.packs(12, 34, 56)
    packs.request("78")
    packs.request("56")
    packs.start()
    wait_until(lambda: not packs._wanted)  # the clock stands still
    assert [title[-2:] for title in shop.bot.titles.values()] == ["56", "78", "12", "34"]


def test_a_stop_does_not_wait_for_qq_and_no_pack_is_made_after_it(shop, monkeypatch):
    asked, answer, get = threading.Event(), threading.Event(), requests.get

    def slow(url, timeout, headers):
        asked.set()
        answer.wait(10)
        return get(url, timeout, headers)

    monkeypatch.setattr(shop_sticker.requests, "get", slow)
    monkeypatch.setattr(qq_sticker, "JOIN_TIMEOUT", 0.1)
    packs = shop.packs("12")
    packs.start()
    assert asked.wait(5)
    packs.stop()
    assert packs._thread.is_alive()
    answer.set()
    packs._thread.join(5)
    assert not packs._thread.is_alive() and not shop.bot.calls


def test_a_file_that_telegram_refuses_is_the_only_one_left_out(shop, monkeypatch, caplog):
    files = iter([b"one", b"two", b"three"])
    monkeypatch.setattr(qq_sticker, "make_sticker", lambda data, must_fit: ("static", next(files), "sticker.webp"))
    shop.bot.refused = b"one"
    packs = shop.packs("12")
    packs.start()
    wait_until(lambda: not packs._wanted)
    assert shop.bot.calls.count("add_sticker_to_set") == 1
    assert shop.saved("12a", "12b", "12c") == [None, f"{PACK.format(12)}-0", f"{PACK.format(12)}-1"]
    assert "missing: {'12a': 'Telegram refused it: Sticker_video_long'}" in caplog.text


@pytest.mark.parametrize("waits, saved", [(1, [None, 0, 1]), (2, [None, None, None])])
def test_a_pack_that_was_left_incomplete_is_made_again_once_by_the_same_bot(shop, monkeypatch, waits, saved):
    another = shop.add_bot("another_bot")
    files = itertools.cycle([b"one", b"two", b"three"])
    monkeypatch.setattr(shop_sticker, "DELETION_SECONDS", 0.1)
    monkeypatch.setattr(qq_sticker, "make_sticker", lambda data, must_fit: ("static", next(files), "sticker.webp"))
    shop.bot.refused = b"one"
    shop.bot.add_errors += [RetryAfter(800)] * waits
    packs = shop.packs("12")
    packs.start()
    for _ in range(waits):
        wait_until(lambda: packs._wanted["12"] == shop.now + 800)
        assert len(shop.bot.sets[PACK.format(12)]) == 1 and shop.saved("12b") == [None]
        shop.now += 800
        packs.request("12")
    wait_until(lambda: packs._wanted.get("12", math.inf) == math.inf)
    assert shop.bot.calls.count("delete_sticker_set") == 1 and not another.calls
    assert shop.saved("12a", "12b", "12c") == [
        None if index is None else f"{PACK.format(12)}-{index}" for index in saved]


@pytest.mark.parametrize("failing, error", [
    ("make_sticker", TimeoutError("ffmpeg command timed out")),
    ("add_shop_stickers", peewee.OperationalError("server closed the connection"))])
def test_a_series_is_tried_again_after_an_error_that_may_pass(shop, monkeypatch, failing, error):
    owner = qq_sticker if failing == "make_sticker" else shop.db
    original, errors = getattr(owner, failing), [error]

    def fails_once(*args, **kwargs):
        if errors:
            raise errors.pop()
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, failing, fails_once)
    packs = shop.packs("12")
    packs.start()
    wait_until(lambda: packs._wanted["12"] == 1000 + qq_sticker.SET_RETRY_SECONDS)
    shop.now += qq_sticker.SET_RETRY_SECONDS
    packs.request("12")
    wait_until(lambda: not packs._wanted)
    assert shop.bot.calls.count("create_new_sticker_set") == 1
    assert shop.saved("12c") == [f"{PACK.format(12)}-2"]


@pytest.mark.parametrize("raw300, png, expected", [
    (picture("red", "GIF", "RGB"), picture((250, 5, 5, 255)), "png"),
    (picture("red", "GIF", "RGB"), picture("red", side=60), "png"),
    (picture("red", "GIF", "RGB"), picture("blue"), "gif"),  # the PNG shows something else
    (picture("red", "GIF", "RGB"), None, "gif"),
    (None, picture("blue"), "png"),
    (gif(2, 100), None, "gif"),
    (None, None, None)])
def test_a_still_sticker_is_made_from_the_png_if_it_shows_the_same(shop, monkeypatch, raw300, png, expected):
    packs = shop.packs()
    monkeypatch.setattr(packs, "_fetch", lambda url: png if url.endswith("/ab/abc/300x300.png") else raw300)
    assert packs._picture("abc") == {"png": png, "gif": raw300, None: None}[expected]
