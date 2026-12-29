"""One complete Telegram sticker pack for each series of QQ's sticker shop.

On a picture with the sticker mark (see ``qq_sticker``) the QQ slave also names the shop sticker and its
series, under ``VENDOR_KEY``. A series that is seen for the first time is read from QQ's public servers
and made into one sticker set of the main bot, owned by the first admin and titled like the series. The
file ID of each sticker in the set is saved under the sticker's QQ ID, and the sticker is sent with it
from then on. Until then it is sent like any other QQ sticker. While Telegram lets the main bot make no
set, the next auxiliary bot makes it.

One background thread with its own bots does this, one series at a time, so no message waits for it.
"""

import asyncio
import io
import json
import logging
import math
import threading
import time
from collections.abc import Collection, Iterable
from contextlib import AsyncExitStack, suppress
from typing import TYPE_CHECKING

import peewee
import requests
import telegram
from PIL import Image, ImageChops, ImageStat
from telegram import InputFile, InputSticker, Sticker
from telegram.error import BadRequest, RetryAfter, TelegramError

from . import qq_sticker
from .custom_emoji import _SET_MISSING_MARKERS, user_emoji_set_name
from .qq_sticker import NotConvertible, _SetFailed

if TYPE_CHECKING:
    from .db import DatabaseManager

logger = logging.getLogger(__name__)

VENDOR_KEY = "blueset.telegram.qq_shop_sticker"
"""A slave sets this ``vendor_specific`` key to ``{"series": <ID>, "sticker": <ID>}`` on a shop sticker. If
``DatabaseManager.get_qq_sticker`` has a file ID for the sticker, a text with its name does instead of the picture."""

FETCH_TIMEOUT = (5, 10)
"""Seconds to connect to one address of QQ's servers, and to wait for data."""
FETCH_TRIES = 8
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/160.0.0.0 Mobile Safari/537.36",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "sec-ch-ua": '"Chromium";v="160", "Google Chrome";v="160", "Not)A;Brand";v="99"',
    "sec-ch-ua-mobile": "?1",
    "sec-ch-ua-platform": '"Android"',
}
"""What Chrome on an Android phone sends with every request over https. The name and the place of "Not)A;Brand" go with
the version. ``Accept`` is left to ``requests``: for a browser's, QQ may send the pictures in another format."""
PNG_DIFFERENCE = 20
"""How much the PNG of a still sticker may differ from its GIF (0 to 255); beyond that it shows something else."""
DELETION_SECONDS = 100.0
"""How long to wait after deleting a pack; for about a minute Telegram refuses to add to a new one of its name."""
SETTLE_SECONDS = 5.0
"""How long a new pack is not used; at first Telegram may refuse its stickers to the other bots."""


class ShopStickerPacks:
    """Makes the packs; those of the listed ``series`` when no newly seen one waits."""

    def __init__(self, db: 'DatabaseManager', bots: dict[str | None, telegram.Bot],
                 owner_user_id: int, series: Iterable[object]) -> None:
        self._db = db
        self._bots = bots  # by username, the main bot first
        self._owner = owner_user_id
        # Set names without the bot: a pack that another bot made is as good.
        self._saved = {name.partition("_by_")[0] for name in db.qq_sticker_set_names()}
        self._wanted = {str(one): 0.0 for one in series if f"qq_shop_{one}" not in self._saved}
        """Series without a pack, and when each may be tried."""
        self._listed = set(self._wanted)  # those that no message has asked for
        self._remade: set[str] = set()  # those whose incomplete pack was deleted; once in a run is enough
        self._paused_until = dict.fromkeys(bots, 0.0)  # worker thread only, like the next one
        self._maker = next(iter(bots))  # the bot at work
        self._wakeup = threading.Condition()
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def _name(series: str, bot: str | None) -> str:
        return user_emoji_set_name(f"qq_shop_{series}", 1, bot)

    def request(self, series: str) -> None:
        """Have the pack of this series made soon, unless there is one. Does not block."""
        with self._wakeup:
            if f"qq_shop_{series}" not in self._saved:
                self._listed.discard(series)
                self._wanted.setdefault(series, 0.0)
                self._wakeup.notify()

    def start(self) -> None:
        self._thread = threading.Thread(target=lambda: asyncio.run(self._run()),
                                        name="ETM QQ shop sticker packs", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop the worker and wait for it for a bounded time; the next start takes over a pack not saved yet."""
        with self._wakeup:
            self._stopping.set()
            self._wakeup.notify()
        if self._thread is not None:
            self._thread.join(qq_sticker.JOIN_TIMEOUT)

    # -- worker ------------------------------------------------------------

    async def _run(self) -> None:
        async with AsyncExitStack() as stack:
            for bot in self._bots.values():
                await stack.enter_async_context(bot.request)
            while (series := self._next()) is not None:
                try:
                    await self._make(series)
                except Exception as error:
                    again = getattr(error, "seconds", math.inf)  # else at the next start
                    if isinstance(error, (TimeoutError, peewee.PeeweeException)):  # ffmpeg or the database
                        again = qq_sticker.SET_RETRY_SECONDS
                    if isinstance(error, TelegramError):
                        pause = self._pause(error)
                        again = math.inf if isinstance(error, BadRequest) else pause
                    logger.warning("QQ shop series %s has no sticker pack yet: %s", series, error,
                                   exc_info=not isinstance(error, (_SetFailed, TelegramError)))
                    with self._wakeup:
                        self._wanted[series] = time.monotonic() + again

    def _next(self) -> str | None:
        """Wait for a series that may be made now, a newly seen one first; ``None`` when the bridge stops."""
        with self._wakeup:
            while not self._stopping.is_set():
                now, paused_until = time.monotonic(), min(self._paused_until.values())
                ready = [series for series, due in self._wanted.items() if max(due, paused_until) <= now]
                if ready:
                    return min(ready, key=lambda series: (series in self._listed, self._wanted[series]))
                due = max(paused_until, min(self._wanted.values(), default=math.inf))
                self._wakeup.wait(min(due - now, threading.TIMEOUT_MAX))
        return None

    def _pause(self, error: TelegramError) -> float:
        """Note how many seconds the bot at work makes no pack; without end if it cannot make any for the owner."""
        unknown_owner = "user not found" in error.message.lower()
        seconds = math.inf if unknown_owner else qq_sticker.QQStickers._set_failed(error).seconds
        self._paused_until[self._maker] = max(self._paused_until[self._maker], time.monotonic() + seconds)
        return seconds

    def _free_bot(self, bots: Collection[str | None]) -> str | None:
        """The first of these bots that may make a pack now."""
        now = time.monotonic()
        bot = min(bots, key=lambda one: max(self._paused_until[one], now))
        if self._paused_until[bot] > now:
            raise _SetFailed("no bot may make it now", self._paused_until[bot] - now)
        return bot

    async def _make(self, series: str) -> None:
        content = self._fetch(f"https://i.gtimg.cn/club/item/parcel/{series[-1]}/{series}_android.json")
        if content is None:
            raise _SetFailed("QQ does not know it", math.inf)
        listing = json.loads(content)
        pictures = {image["id"]: self._picture(image["id"]) for image in listing["imgs"]}
        stickers: dict[str, InputSticker] = {}
        missing: dict[str, str] = {}
        for sticker, picture in pictures.items():
            self._check_stop()
            try:
                if picture is None:
                    raise NotConvertible("QQ has no picture")
                sticker_format, content, filename = qq_sticker.make_sticker(picture, must_fit=True)
                stickers[sticker] = InputSticker(InputFile(content, filename=filename, attach=True),
                                                 [qq_sticker.STICKER_EMOJI], sticker_format)
            except NotConvertible as error:
                missing[sticker] = str(error)
        self._maker, main_bot = next(iter(self._bots.items()))
        begun = [one for one in self._bots if await self._read(main_bot, self._name(series, one))]
        self._maker = self._free_bot(begun[:1] or self._bots)  # a pack is finished by the bot that began it
        bot, name = self._bots[self._maker], self._name(series, self._maker)
        in_pack = await self._read(bot, name)
        if in_pack and len(in_pack) != len(stickers) and series not in self._remade:
            logger.warning("Making %s again: an earlier try left it with %d of %d stickers",
                           name, len(in_pack), len(stickers))
            self._remade.add(series)
            await bot.delete_sticker_set(name)
            self._check_stop(DELETION_SECONDS)
            in_pack = ()
        if not in_pack:
            bot, name = await self._create(series, listing["name"], stickers, missing)
            in_pack = await self._read(bot, name)
        if len(in_pack) != len(stickers):
            raise _SetFailed(f"{name} has {len(in_pack)} stickers and not {len(stickers)}", math.inf)
        self._check_stop(SETTLE_SECONDS)
        self._db.add_shop_stickers({sticker: one.file_id for sticker, one in zip(stickers, in_pack)}, name)
        with self._wakeup:
            del self._wanted[series]
            self._saved.add(f"qq_shop_{series}")
        logger.log(logging.WARNING if missing else logging.INFO,
                   "Sticker pack %s has %d stickers of QQ shop series %s (%s); missing: %s",
                   name, len(stickers), series, listing["name"], missing or "none")

    def _check_stop(self, wait: float = 0) -> None:
        if self._stopping.wait(wait):
            raise _SetFailed("the bridge stops")

    def _fetch(self, url: str) -> bytes | None:
        """What QQ has at this address, or ``None`` if it says that there is nothing."""
        for _ in range(FETCH_TRIES):
            self._check_stop()
            with suppress(requests.RequestException):
                answer = requests.get(url, timeout=FETCH_TIMEOUT, headers=BROWSER_HEADERS)
                if answer.status_code == 404:
                    return None
                if answer.ok and answer.content:
                    return answer.content
        raise _SetFailed(f"no answer from {url}")

    def _picture(self, sticker: str) -> bytes | None:
        """The picture of a sticker: the GIF of an animated one, else the PNG, which has more colors.

        For some stickers the PNG shows another picture or another part of it than the chat does.
        """
        url = f"https://gxh.vip.qq.com/club/item/parcel/item/{sticker[:2]}/{sticker}"
        gif = self._fetch(f"{url}/raw300.gif")
        shown = Image.open(io.BytesIO(gif)) if gif else None
        if getattr(shown, "is_animated", False):
            return gif
        png = self._fetch(f"{url}/300x300.png")
        if shown is None or png is None:
            return png or gif
        image = Image.open(io.BytesIO(png)).convert("RGBA").resize(shown.size)
        opaque = image.getchannel("A").point(lambda alpha: 255 if alpha == 255 else 0)
        difference = ImageChops.difference(shown.convert("RGB"), image.convert("RGB"))
        return png if sum(ImageStat.Stat(difference, opaque).mean) / 3 <= PNG_DIFFERENCE else gif

    @staticmethod
    async def _read(bot: telegram.Bot, name: str) -> tuple[Sticker, ...]:
        """The stickers of this pack; none if it does not exist."""
        try:
            return (await bot.get_sticker_set(name)).stickers
        except BadRequest as error:
            if any(marker in error.message.lower() for marker in _SET_MISSING_MARKERS):
                return ()
            raise

    async def _create(self, series: str, title: str, stickers: dict[str, InputSticker],
                      missing: dict[str, str]) -> tuple[telegram.Bot, str]:
        """Create the pack in one call, with the next bot if Telegram lets this one make none now. If Telegram
        refuses a file, add the stickers one by one and move the refused ones to ``missing``."""
        exists, calls = False, [list(stickers)]
        while calls:
            bot, name = self._bots[self._maker], self._name(series, self._maker)
            ids = calls.pop(0)
            files = [stickers[one] for one in ids]
            try:
                if exists:
                    self._check_stop()
                    await bot.add_sticker_to_set(user_id=self._owner, name=name, sticker=files[0])
                else:
                    await bot.create_new_sticker_set(user_id=self._owner, name=name, title=title, stickers=files,
                                                     sticker_type=Sticker.REGULAR)
                exists = True
            except TelegramError as error:
                if not (isinstance(error, BadRequest)
                        and any(marker in error.message.lower() for marker in qq_sticker._PICTURE_MARKERS)):
                    if exists or (self._pause(error) < math.inf and not isinstance(error, RetryAfter)):
                        raise
                    logger.warning("Telegram refuses to make %s: %s", name, error)
                    self._maker = self._free_bot(self._bots)
                    calls.insert(0, ids)
                elif len(ids) > 1:
                    calls = [[one] for one in ids]
                else:
                    missing[ids[0]] = f"Telegram refused it: {error}"
                    del stickers[ids[0]]
        return bot, name  # pyrefly: ignore[unbound-name]  # calls starts with one batch
