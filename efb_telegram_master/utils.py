# coding=utf-8

import base64
import datetime
import html
import json
import logging
import os
import re
import subprocess
import threading
import urllib.parse
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from tempfile import NamedTemporaryFile
from typing import Any, Dict, NamedTuple, Optional, Tuple, TYPE_CHECKING, BinaryIO, IO, cast

import ffmpeg
import telegram
from PIL import Image, ImageOps
from ffmpeg._utils import convert_kwargs_to_cmd_line_args
from typing_extensions import NewType

from ehforwarderbot import Channel
from ehforwarderbot.chat import BaseChat, ChatMember, GroupChat, PrivateChat, SystemChat
from ehforwarderbot.message import LinkAttribute
from ehforwarderbot.types import ChatID, ModuleID
from .locale_mixin import LocaleMixin

if TYPE_CHECKING:
    from . import TelegramChannel
    from .db import DatabaseManager

FFMPEG_TIMEOUT = 60
GIF_SIZE_LIMIT = 1_000_000
GIF_RETRY_FPS = 12
DEFAULT_TIMEZONE = ZoneInfo("Asia/Shanghai")
AGGREGATION_CHAT_TYPES = ("group", "private", "system", "official_account")
TOPIC_GROUP_CHAT_TYPES = tuple(chat_type for chat_type in AGGREGATION_CHAT_TYPES if chat_type != "system")


def format_message_time(value: datetime.datetime, display_timezone: ZoneInfo = DEFAULT_TIMEZONE, *,
                        date: bool = False, hour12: bool = False) -> str:
    """Display saved timestamps, interpreting naive values in the host local zone."""
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.astimezone()
    return value.astimezone(display_timezone).strftime(
        "%Y-%m-%d %H:%M:%S" if date else "%I:%M:%S" if hour12 else "%H:%M:%S")


def removed_text(text: str) -> str:
    # Code/pre entities cannot be nested inside Telegram strikethrough entities.
    return f"<s>{html.escape(text)}</s>" if text else "[message removed]"


def link_text(attributes: LinkAttribute, body: str, *, as_html: bool = False) -> str:
    """Render a link's title, description and optional source note."""
    title = attributes.title or attributes.url
    description = attributes.description or ""
    thumbnail = "🔗"
    if as_html:
        image = urllib.parse.quote(attributes.image or "", safe="?=&#:/")
        thumbnail = f'<a href="{image}">🔗</a>' if image else thumbnail
        title = f'<a href="{urllib.parse.quote(attributes.url, safe="?=&#:/")}">{html.escape(title)}</a>'
        description = html.escape(description)
    text = f"{thumbnail} {title}\n{description}"
    return text + ("\n\n" + body if body else "")


def removal_edit(media_type: str, text: str, *, prefix: str = "", link: Optional[LinkAttribute] = None):
    """Retain the Telegram message and edit its text, its media caption, or a sticker's buttons."""
    if link is not None:
        text = link_text(link, text)
    header = prefix + "\n" if prefix else ""
    text = header + text
    entities = [telegram.MessageEntity(telegram.MessageEntity.STRIKETHROUGH, 0,
                                      len(text.encode("utf-16-le")) // 2)] if text else []
    if link is not None:
        title = link.title or link.url
        entities.append(telegram.MessageEntity(telegram.MessageEntity.TEXT_LINK,
            len((header + "🔗 ").encode("utf-16-le")) // 2, len(title.encode("utf-16-le")) // 2,
            url=urllib.parse.quote(link.url, safe="?=&#:/")))
        if link.image:
            entities.append(telegram.MessageEntity(telegram.MessageEntity.TEXT_LINK,
                len(header.encode("utf-16-le")) // 2, 2, url=urllib.parse.quote(link.image, safe="?=&#:/")))
    if media_type == "Text":
        return "edit_message_text", dict(text=text or "[message removed]", entities=entities, parse_mode=None)
    if media_type in ("Sticker", "AnimatedSticker", "VideoSticker"):
        # A sticker has no caption: its buttons, which show the header, say that it was removed.
        rows = [[telegram.InlineKeyboardButton(str(prefix), callback_data="void")]] if prefix else []
        rows.append([telegram.InlineKeyboardButton("[message removed]", callback_data="void")])
        return "edit_message_reply_markup", {"reply_markup": telegram.InlineKeyboardMarkup(rows)}
    return "edit_message_caption", dict(caption=text or "[message removed]", caption_entities=entities, parse_mode=None)


_WECHAT_QUOTE_RE = re.compile(r"^「(.+?)」\n-[\- ]{10,80}\n", re.DOTALL)


class WeChatQuote(NamedTuple):
    """A quote block at the start of a WeChat text: ``「sender：quoted text」`` and a dashed divider line."""
    sender: str | None
    body: str
    content_end: int
    """Offset of the closing ``」`` in the text."""
    end: int
    """Offset of the first character after the divider line."""


def parse_wechat_quote(text: str) -> WeChatQuote | None:
    """Parse the quote block a WeChat slave puts in front of a reply, or None if the text has none."""
    if not text.startswith("「"):
        return None
    found = _WECHAT_QUOTE_RE.match(text)
    if found is None:
        return None
    content = found.group(1)
    sender: str | None = None
    body = content
    for index, char in enumerate(content):
        if char in "：:":
            sender = content[:index].strip().lstrip("@").strip() or None
            body = content[index + 1:]
            break
    return WeChatQuote(sender, " ".join(body.split()), found.end(1), found.end())


def quote_text_key(text: str) -> str:
    """Whitespace-normalised text, with any leading quote block removed, for comparing a quote with a stored message."""
    quote = parse_wechat_quote(text) if text.startswith("「") else None
    if quote is not None:
        text = text[quote.end:]
    return " ".join(text.split())


TelegramChatID = NewType('TelegramChatID', int)
TopicGroup = TelegramChatID | dict[str, TelegramChatID] | None
TelegramTopicID = NewType('TelegramTopicID', int)
TelegramMessageID = NewType('TelegramMessageID', int)
TgChatMsgIDStr = NewType('TgChatMsgIDStr', str)
EFBChannelChatIDStr = NewType('EFBChannelChatIDStr', str)
OldMsgID = Tuple[TelegramChatID, TelegramMessageID]
# TelegramChatID = Union[str, int]
# TelegramMessageID = Union[str, int]
# TgChatMsgIDStr = str
# EFBChannelChatIDStr = str


# The line that stands for a media file sent without text, as an emoji.
MEDIA_PROMPT_EMOJI = {"picture": "🖼️", "file": "📄", "video": "🎥"}


def media_prompt(kind: str, setting: str, gettext: Callable[[str], str]) -> str:
    """The line that stands for a picture, file or video sent without text,
    per the ``default_media_prompt`` setting; empty when it is disabled."""
    if setting == "emoji":
        return MEDIA_PROMPT_EMOJI[kind]
    if setting == "text":
        return {"picture": gettext("Sent a picture."), "file": gettext("Sent a file."),
                "video": gettext("Sent a video.")}[kind]
    return ""


class ExperimentalFlagsManager(LocaleMixin):

    DEFAULT_VALUES = {
        "chats_per_page": 10,
        "multiple_slave_chats": True,
        "network_error_prompt_interval": 100,
        "prevent_message_removal": True,
        "auto_locale": True,
        "retry_on_error": False,
        "send_image_as_file": False,
        "message_muted_on_slave": "normal",
        "your_message_on_slave": "silent",
        "animated_stickers": False,
        "send_to_last_chat": "warn",
        "default_media_prompt": "emoji",
        "api_base_url": None,
        "api_base_file_url": None,
        "local_tdlib_api": False,
        "topic_group": None,
        "topic_channel_emoji": True,
        "topic_chat_type_emoji": True,
        "timezone": DEFAULT_TIMEZONE.key,
        # Concurrent outbound sends; also sizes the HTTP connection pool.
        "send_worker_count": 8,
        "text_aggregation": False,
        "text_aggregation_origins": None,
        "text_aggregation_chat_types": None,
        "text_aggregation_rules": None,
        "text_aggregation_window_seconds": 3,
        "text_aggregation_idle_seconds": 1800,
        "text_aggregation_max_members": 200,
        "text_aggregation_max_payload_bytes": 256 * 1024,
        "wechat_quote_reply": False,
    }

    @staticmethod
    def get_temp_dir(channel: 'TelegramChannel') -> Optional[str]:
        """Get the temp directory for creating temporary files.

        When using local TDLIB API with Docker, temp files need to be created
        in a directory that is shared between the host and the container.

        Extracts the directory path from api_base_file_url if configured.
        For example: file:///var/lib/telegram-bot-api -> /var/lib/telegram-bot-api

        Returns:
            The temp directory path if local_tdlib_api and api_base_file_url are configured,
            otherwise None (use system default).
        """
        if channel.flag("local_tdlib_api") and channel.flag("api_base_file_url"):
            from urllib.parse import urlparse
            parsed = urlparse(channel.flag("api_base_file_url"))
            if parsed.scheme == "file" and parsed.path:
                return parsed.path
        return None

    def __init__(self, channel: 'TelegramChannel'):
        self.channel = channel
        self.config: Dict[str, Any] = ExperimentalFlagsManager.DEFAULT_VALUES.copy()
        self.config.update(channel.config.get('flags', dict()) or dict())
        aggregation_origins = self.config["text_aggregation_origins"]
        if aggregation_origins is not None and (
                not isinstance(aggregation_origins, list)
                or any(not isinstance(origin, str) or not origin.strip() for origin in aggregation_origins)):
            raise ValueError("flags.text_aggregation_origins must be null or a list of non-empty source IDs")
        aggregation_chat_types = self.config["text_aggregation_chat_types"]
        if aggregation_chat_types is not None and (
                not isinstance(aggregation_chat_types, list)
                or any(not isinstance(chat_type, str) or chat_type not in AGGREGATION_CHAT_TYPES
                       for chat_type in aggregation_chat_types)):
            raise ValueError("flags.text_aggregation_chat_types must be null or a list of group, private, system, official_account")
        aggregation_rules = self.config["text_aggregation_rules"]
        if aggregation_rules is not None:
            if not isinstance(aggregation_rules, list):
                raise ValueError("flags.text_aggregation_rules must be null or a list of rules")
            for rule in aggregation_rules:
                if (not isinstance(rule, dict) or set(rule) != {"origins", "chat_types"}
                        or not isinstance(rule["origins"], list) or not rule["origins"]
                        or any(not isinstance(origin, str) or not origin.strip() for origin in rule["origins"])
                        or not isinstance(rule["chat_types"], list) or not rule["chat_types"]
                        or any(not isinstance(chat_type, str) or chat_type not in AGGREGATION_CHAT_TYPES
                               for chat_type in rule["chat_types"])):
                    raise ValueError("flags.text_aggregation_rules rules require non-empty origins and chat_types lists; "
                                     "chat_types supports group, private, system, official_account")
        for topic_emoji_flag in ("topic_channel_emoji", "topic_chat_type_emoji"):
            if type(self.config[topic_emoji_flag]) is not bool:
                raise ValueError(f"flags.{topic_emoji_flag} must be true or false")
        if type(self.config["wechat_quote_reply"]) is not bool:
            raise ValueError("flags.wechat_quote_reply must be true or false")
        try:
            timezone_name = self.config["timezone"]
            if not isinstance(timezone_name, str):
                raise ValueError("Timezone name must be a string")
            self.timezone = ZoneInfo(timezone_name)
        except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("flags.timezone must be a valid IANA time zone, such as Asia/Shanghai") from exc
        if self.config.get("topic_group") is None and channel.config.get("topic_group") is not None:
            self.config["topic_group"] = channel.config["topic_group"]
        topic_group = self.config["topic_group"]
        if topic_group is not None and topic_group is not False:
            if isinstance(topic_group, dict):
                valid_topic_group = (
                    set(topic_group) <= set(TOPIC_GROUP_CHAT_TYPES)
                    and all(isinstance(forum, int) and not isinstance(forum, bool) for forum in topic_group.values()))
            else:
                # A chat ID quoted as a string has always been accepted for a single forum.
                valid_topic_group = isinstance(topic_group, (int, str)) and not isinstance(topic_group, bool)
            if not valid_topic_group:
                raise ValueError("flags.topic_group must be null, a chat ID, or a mapping of "
                                 "group, private, official_account to chat IDs")

    def __call__(self, flag_key: str) -> Any:
        if flag_key not in self.config:
            raise ValueError(self._("{0} is not a valid experimental flag").format(flag_key))
        return self.config[flag_key]

    def allows_text_aggregation(self, chat: BaseChat, origin: str, override: Optional[bool] = None) -> bool:
        if override is not None:
            return override
        chat_type = chat_type_of(chat)
        rules = self.config["text_aggregation_rules"]
        if rules is not None:
            return any((chat.module_id in rule["origins"] or origin in rule["origins"])
                       and chat_type in rule["chat_types"] for rule in rules)
        origins = self.config["text_aggregation_origins"]
        chat_types = self.config["text_aggregation_chat_types"]
        return ((origins is None or chat.module_id in origins or origin in origins)
                and (chat_types is None or chat_type in chat_types))


def chat_type_of(chat: BaseChat) -> str | None:
    """Classify a chat as one of ``AGGREGATION_CHAT_TYPES``, or None for other chat classes."""
    if isinstance(chat, PrivateChat):
        return "official_account" if (chat.vendor_specific or {}).get("is_mp") is True else "private"
    if isinstance(chat, GroupChat):
        return "group"
    if isinstance(chat, SystemChat):
        return "system"
    return None


def topic_forum_ids(topic_group: TopicGroup) -> list[TelegramChatID]:
    """Every forum chat configured by ``topic_group``."""
    if isinstance(topic_group, dict):
        return list(topic_group.values())
    return [topic_group] if topic_group else []


def topic_forum_for(topic_group: TopicGroup, slave_uid: EFBChannelChatIDStr, chat_type: str | None,
                    db: 'DatabaseManager') -> TelegramChatID | None:
    """Choose the forum chat that holds the topic of a remote chat.

    ``chat_type`` is the classification from ``chat_type_of``, or None when the type is not known (for
    example, the chat can no longer be resolved).

    A single chat ID is used for every chat. A mapping picks the forum by chat type, falling back to the
    ``private`` entry. With a mapping, a chat that already has a topic stays in the forum of that topic.
    System chats and chats without a forum stay in the main chat (None).
    """
    if not topic_group or chat_type == "system":
        return None
    if not isinstance(topic_group, dict):
        return TelegramChatID(topic_group)
    existing = db.get_topic_chat_id(slave_uid)
    if existing is not None:
        return existing
    forum = topic_group.get(chat_type or "private") or topic_group.get("private")
    return TelegramChatID(forum) if forum else None


def b64en(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def b64de(s: str) -> str:
    missing_padding = len(s) % 4
    if missing_padding:
        s += '=' * (4 - missing_padding)
    return base64.urlsafe_b64decode(s).decode()


def message_id_to_str(chat_id: Optional[TelegramChatID] = None,
                      message_id: Optional[TelegramMessageID] = None,
                      update: Optional[telegram.Update] = None) -> TgChatMsgIDStr:
    """
    Convert an unique identifier of Telegram message to a string.

    Args:
        update: PTB update object, provide either this or the other 2 below
        chat_id: Chat ID
        message_id: Message ID

    Returns:
        String representation of the message ID
    """
    if update and (chat_id or message_id):
        raise ValueError("update and (chat_id, message_id) is mutual exclusive.")
    if not update and not (chat_id and message_id):
        raise ValueError("Either update or (chat_id, message_id) is to be provided.")
    if update and update.effective_message and update.effective_chat:
        chat_id = TelegramChatID(update.effective_chat.id)
        message_id = TelegramMessageID(update.effective_message.message_id)
    return TgChatMsgIDStr(f"{chat_id}.{message_id}")


def message_id_str_to_id(s: TgChatMsgIDStr) -> Tuple[TelegramChatID, TelegramMessageID]:
    """
    Reverse of message_id_to_str.
    Returns:
        chat_id, message_id
    """
    msg_ids = s.split(".", 1)
    return TelegramChatID(int(msg_ids[0])), TelegramMessageID(int(msg_ids[1]))


def chat_id_to_str(channel_id: Optional[ModuleID] = None, chat_uid: Optional[ChatID] = None,
                   group_id: Optional[ChatID] = None,
                   chat: Optional[BaseChat] = None, channel: Optional[Channel] = None) -> EFBChannelChatIDStr:
    """
    Convert an unique identifier to EFB chat to a string.

    (chat|((channel|channel_id), chat_uid)) must be provided.

    Returns:
        String representation of the chat
    """

    if not chat and not chat_uid:
        raise ValueError("Either chat or the other set must be provided.")
    if chat and chat_uid:
        raise ValueError("Either chat or the other set must be provided, but not both.")
    if chat_uid and channel_id and channel:
        raise ValueError("channel_id and channel is mutual exclusive.")

    if chat:
        channel_id = chat.module_id
        chat_uid = chat.uid
        if isinstance(chat, ChatMember):
            group_id = chat.chat.uid
    if channel:
        channel_id = channel.channel_id
    if group_id is None:
        return EFBChannelChatIDStr(f"{channel_id} {chat_uid}")

    return EFBChannelChatIDStr(f"{channel_id} {chat_uid} {group_id}")


def chat_id_str_to_id(s: EFBChannelChatIDStr) -> Tuple[ModuleID, ChatID, Optional[ChatID]]:
    """
    Reverse of chat_id_to_str.
    Returns:
        channel_id, chat_uid, group_id
    """
    ids = s.split(" ", 2)
    channel_id = ModuleID(ids[0])
    chat_uid = ChatID(ids[1])
    if len(ids) < 3:
        group_id = None
    else:
        group_id = ChatID(ids[2])
    return channel_id, chat_uid, group_id


def _copy_binary_stream(src: BinaryIO, dst: BinaryIO, chunk_size: int = 64 * 1024) -> None:
    while True:
        chunk = src.read(chunk_size)
        if not chunk:
            break
        dst.write(chunk)


def _run_ffmpeg_command(args, *, input_data: Optional[bytes] = None) -> bytes:
    try:
        completed = subprocess.run(
            args,
            input=input_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=FFMPEG_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"ffmpeg command timed out after {FFMPEG_TIMEOUT} seconds") from exc
    if completed.returncode != 0:
        raise ffmpeg.Error(args[0], completed.stdout, completed.stderr)
    return cast(bytes, completed.stdout)


def _write_stream_to_process(stream: IO[bytes], process: subprocess.Popen) -> None:
    assert process.stdin
    try:
        _copy_binary_stream(cast(BinaryIO, stream), cast(BinaryIO, process.stdin))
    except Exception:
        process.kill()
        raise
    finally:
        process.stdin.close()


def _read_process_stream(stream: IO[bytes], output: BytesIO) -> None:
    _copy_binary_stream(cast(BinaryIO, stream), output)


def _run_ffmpeg_stream_command(args, input_stream: IO[bytes]) -> bytes:
    process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout = BytesIO()
    stderr = BytesIO()
    try:
        from threading import Thread

        assert process.stdout
        assert process.stderr
        writer = Thread(target=_write_stream_to_process, args=(input_stream, process), daemon=True)
        stdout_reader = Thread(target=_read_process_stream, args=(process.stdout, stdout), daemon=True)
        stderr_reader = Thread(target=_read_process_stream, args=(process.stderr, stderr), daemon=True)
        writer.start()
        stdout_reader.start()
        stderr_reader.start()
        process.wait(timeout=FFMPEG_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        process.wait()
        raise TimeoutError(f"ffmpeg command timed out after {FFMPEG_TIMEOUT} seconds") from exc
    writer.join(timeout=1)
    stdout_reader.join(timeout=1)
    stderr_reader.join(timeout=1)
    out = stdout.getvalue()
    err = stderr.getvalue()
    if process.returncode != 0:
        raise ffmpeg.Error(args[0], out, err)
    return out


PHOTO_SIDE = 2560
"""Telegram makes any photo at most this wide and high."""
_smaller_photo_lock = threading.Lock()


def smaller_photo(file: IO[bytes]) -> IO[bytes] | None:
    """A copy of a picture that is small enough for a Telegram photo, or None if it cannot be made.

    Only one is made at a time, as each needs the memory for all the pixels of the picture.
    """
    with _smaller_photo_lock:
        photo = NamedTemporaryFile(suffix=".jpg")
        try:
            file.seek(0)
            image: Image.Image = Image.open(file)
            profile = image.info.get("icc_profile")
            if image.mode in ("1", "P", "LA", "PA") or "transparency" in image.info:
                image = image.convert("RGBA")
            image.thumbnail((PHOTO_SIDE, PHOTO_SIDE))
            image = ImageOps.exif_transpose(image)
            if image.mode == "RGBA":
                image = Image.alpha_composite(Image.new("RGBA", image.size, "white"), image).convert("RGB")
            # Telegram makes a JPEG of any photo: it refuses AVIF, and a WebP looks no better and takes longer to make.
            image.save(photo, "JPEG", quality=90, icc_profile=profile)
            if photo.tell() <= telegram.constants.FileSizeLimit.PHOTOSIZE_UPLOAD:
                photo.seek(0)
                return photo
        except Exception as error:  # noqa: BLE001 - Pillow raises errors of many kinds for a broken or very large picture
            logging.getLogger(__name__).warning("Could not make a smaller copy of a picture: %r", error)
        photo.close()
        return None


TELEGRAM_READS_VIDEO = 10 * 1024 * 1024
"""Telegram finds out the size, duration and thumbnail of a video itself only up to this many bytes."""


def video_details(path: Path) -> dict[str, Any]:
    """The width and height a video is shown with, its thumbnail and its duration, as far as they can be read."""
    details: dict[str, Any] = {}
    try:
        # ffmpeg turns the picture if the file says so.
        image = Image.open(BytesIO(_run_ffmpeg_command(
            ["ffmpeg", "-i", str(path), "-frames:v", "1", "-f", "mjpeg", "pipe:"])))
        details["width"], details["height"] = image.size
        image.thumbnail((320, 320))
        thumbnail = BytesIO()
        image.save(thumbnail, "JPEG")
        details["thumbnail"] = thumbnail.getvalue()
        metadata = json.loads(_run_ffmpeg_command(["ffprobe", "-show_format", "-of", "json", str(path)]))
        details["duration"] = datetime.timedelta(seconds=round(float(metadata["format"]["duration"])))
    except Exception as error:  # noqa: BLE001 - whatever the reason, the video can be sent
        logging.getLogger(__name__).warning("Could not read the size, thumbnail or duration of a video: %r", error)
    return details


def convert_tgs_to_gif(tgs_file: BinaryIO, gif_file: BinaryIO) -> bool:
    # Import only upon calling the method due to added binary dependencies
    # (libcairo)
    from lottie.exporters.cairo import export_png
    from lottie.parsers.tgs import parse_tgs

    # noinspection PyBroadException
    try:
        animation = parse_tgs(tgs_file)
        # heavy_strip(animation)
        # heavy_strip(animation)
        # animation.tgs_sanitize()
        start, end = int(animation.in_point), int(animation.out_point)
        shown = range(start, end, 5)
        pictures = BytesIO()
        for frame in shown:
            export_png(animation, pictures, frame, 48)
        # ffmpeg makes the GIF, as Pillow 9 draws the transparent parts of most frames black.
        # The frames are spread evenly over the length of the sticker.
        stream = ffmpeg.input("pipe:", format="png_pipe", framerate=len(shown) * animation.frame_rate / (end - start))
        args = _transparent_palette(stream).output("pipe:", format="gif").compile()
        gif_file.write(_run_ffmpeg_command(args, input_data=pictures.getvalue()))
        return True
    except Exception:
        logging.exception("Error occurred while converting TGS to GIF.")
        return False


def _transparent_palette(stream):
    """Keep the transparent background of a stream that becomes a GIF; ffmpeg's default GIF palette drops it."""
    frames = stream.split()
    palette = frames[0].filter("palettegen", reserve_transparent=1)
    return ffmpeg.filter([frames[1], palette], "paletteuse", alpha_threshold=128, dither="none")


if os.name == "nt":
    # Workaround for Windows which cannot open the same file as "read" twice.
    # Using stdin/stdout pipe for IO with ffmpeg.
    # Said to be only working with a few encodings. It seems that Telegram GIF
    # (MP4, h264, soundless) luckily felt in that range.
    #
    # See: https://etm.1a23.studio/issues/90

    def ffprobe(stream: IO[bytes], cmd='ffprobe', **kwargs):
        """Run ffprobe on an input stream and return a JSON representation of the output.

        Code adopted from ffmpeg-python by Karl Kroening (Apache License 2.0).
        Copyright 2017 Karl Kroening

        Raises:
            :class:`ffmpeg.Error`: if ffprobe returns a non-zero exit code,
                an :class:`Error` is returned with a generic error message.
                The stderr output can be retrieved by accessing the
                ``stderr`` property of the exception.
        """
        args = [cmd, '-show_format', '-show_streams', '-of', 'json']
        args += convert_kwargs_to_cmd_line_args(kwargs)
        args += ["-"]

        out = _run_ffmpeg_stream_command(args, stream)
        return json.loads(out.decode('utf-8'))


    def gif_conversion(file: IO[bytes], channel_id: str, webm_sticker: bool = False) -> IO[bytes]:
        """Convert Telegram GIF to real GIF, the NT way.

        If the result is larger than :data:`GIF_SIZE_LIMIT`, convert once more
        at :data:`GIF_RETRY_FPS` frames per second.

        A ``webm_sticker`` keeps its transparent background.
        """
        # Only this decoder reads the transparency of a WebM.
        decoder = {"c:v": "libvpx-vp9"} if webm_sticker else {}
        file.seek(0)

        # Use custom ffprobe command to read from stream
        metadata = ffprobe(file)

        for attempt in range(2):
            gif_file = NamedTemporaryFile(suffix='.gif')
            file.seek(0)

            # Set input/output of ffmpeg to stream
            stream = ffmpeg.input("pipe:", **decoder)
            if attempt == 1:
                stream = stream.filter("fps", fps=GIF_RETRY_FPS)
            if channel_id.startswith("blueset.wechat") and metadata.get('width', 0) > 600:
                # Workaround: Compress GIF for slave channel `blueset.wechat`
                # TODO: Move this logic to `blueset.wechat` in the future
                stream = stream.filter("scale", 600, -2)
            if webm_sticker:
                stream = _transparent_palette(stream)
            # Need to specify file format here as no extension hint presents.
            args = stream.output("pipe:", format="gif").compile()

            # subprocess.Popen would still try to access the file handle instead of
            # using standard IO interface. Not sure if that would work on Windows.
            # Using the most classic buffer and copy via IO interface just to play
            # safe.
            gif_file.write(_run_ffmpeg_stream_command(args, file))
            gif_file.flush()
            if attempt == 0 and os.path.getsize(gif_file.name) > GIF_SIZE_LIMIT:
                gif_file.close()
                continue
            break

        file.close()
        gif_file.seek(0)
        return gif_file

else:
    def gif_conversion(file: IO[bytes], channel_id: str, webm_sticker: bool = False) -> IO[bytes]:
        """Convert Telegram GIF to real GIF, the non-NT way.

        If the result is larger than :data:`GIF_SIZE_LIMIT`, convert once more
        at :data:`GIF_RETRY_FPS` frames per second.

        A ``webm_sticker`` keeps its transparent background.
        """
        # Only this decoder reads the transparency of a WebM.
        decoder = {"c:v": "libvpx-vp9"} if webm_sticker else {}
        file.seek(0)
        metadata = json.loads(_run_ffmpeg_command([
            'ffprobe', '-show_format', '-show_streams', '-of', 'json', file.name,
        ]).decode('utf-8'))

        for attempt in range(2):
            gif_file = NamedTemporaryFile(suffix='.gif')
            stream = ffmpeg.input(file.name, **decoder)
            if attempt == 1:
                stream = stream.filter("fps", fps=GIF_RETRY_FPS)
            if channel_id.startswith("blueset.wechat") and metadata.get('width', 0) > 600:
                # Workaround: Compress GIF for slave channel `blueset.wechat`
                # TODO: Move this logic to `blueset.wechat` in the future
                stream = stream.filter("scale", 600, -2)
            if webm_sticker:
                stream = _transparent_palette(stream)
            args = stream.output(gif_file.name).overwrite_output().compile()
            _run_ffmpeg_command(args)
            if attempt == 0 and os.path.getsize(gif_file.name) > GIF_SIZE_LIMIT:
                gif_file.close()
                continue
            break

        file.close()
        gif_file.seek(0)
        return gif_file
