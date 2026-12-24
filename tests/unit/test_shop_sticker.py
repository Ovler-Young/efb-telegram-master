import contextlib
import io
import itertools
import json
import math
import threading
import time
from types import SimpleNamespace

import peewee
import pytest
import requests
from PIL import Image
from telegram.error import BadRequest, RetryAfter

from efb_telegram_master import qq_sticker, shop_sticker
from efb_telegram_master.db import MsgLog
from efb_telegram_master.queued_log import MESSAGE_PART_VENDOR_KEY
from efb_telegram_master.shop_sticker import VENDOR_KEY, ShopStickerPacks
from tests.unit.test_live_aggregate import source
from tests.unit.test_live_aggregate_runtime import runtime  # noqa: F401
from tests.unit.test_live_aggregate_source import accept_media_edits, fill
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

PACK = "qq_shop_{}_by_etm_bot"


def picture(color, picture_format="PNG", mode="RGBA", side=30):
    out = io.BytesIO()
    Image.new(mode, (side, side), color).save(out, picture_format)
    return out.getvalue()


class ShopBot(FakeStickerBot):
    def __init__(self):
        super().__init__()
        self.request = contextlib.nullcontext()
        self.titles = {}
        self.refused = b"no such file"
        self.add_errors = []
        self.deleted_at = -math.inf

    def _check(self, files):
        if any(self.refused == one.sticker.input_file_content for one in files):
            raise BadRequest("Sticker_video_long")

    async def create_new_sticker_set(self, user_id, name, title, stickers, sticker_type):  # noqa: F811
        self._check(stickers)
        await super().create_new_sticker_set(user_id, name, title, stickers, sticker_type)
        self.titles[name] = title

    async def add_sticker_to_set(self, user_id, name, sticker):
        self._check([sticker])
        if time.monotonic() - self.deleted_at < 0.05:  # a minute at Telegram
            raise BadRequest("Stickerset_invalid")
        if self.add_errors:
            raise self.add_errors.pop()
        await super().add_sticker_to_set(user_id, name, sticker)

    async def delete_sticker_set(self, name):
        self._write("delete_sticker_set")
        del self.sets[name]
        self.deleted_at = time.monotonic()


@pytest.fixture
def shop(runtime, monkeypatch):  # noqa: F811
    """QQ's servers with series of three stickers ``<series>a``, ``<series>b`` and ``<series>c``."""
    db, made = runtime.channel.db, []
    qq = SimpleNamespace(bot=ShopBot(), db=db, silent=set(), gone=set(), now=1000.0)

    def get(url, timeout):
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
        made.append(ShopStickerPacks(db, lambda: qq.bot, "etm_bot", 1, listed))
        return made[-1]

    qq.packs = packs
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


def send_name(stickers, uid, **vendor_specific):  # noqa: F811
    """A shop sticker without its picture."""
    message = source(uid, "[Hello]")
    message.chat.members.append(message.author)
    message.vendor_specific = {VENDOR_KEY: {"series": "12", "sticker": "12b"}, **vendor_specific}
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


def test_packs_are_made_without_a_pause_and_a_newly_seen_series_goes_before_the_listed_ones(shop):
    packs = shop.packs(12, 34, 56)
    packs.request("78")
    packs.request("56")
    packs.start()
    wait_until(lambda: not packs._wanted)  # the clock stands still
    assert [title[-2:] for title in shop.bot.titles.values()] == ["56", "78", "12", "34"]


def test_a_stop_does_not_wait_for_qq_and_no_pack_is_made_after_it(shop, monkeypatch):
    asked, answer, get = threading.Event(), threading.Event(), requests.get

    def slow(url, timeout):
        asked.set()
        answer.wait(10)
        return get(url, timeout=timeout)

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
def test_a_pack_that_was_left_incomplete_is_made_again_once(shop, monkeypatch, waits, saved):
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
    assert shop.bot.calls.count("delete_sticker_set") == 1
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
