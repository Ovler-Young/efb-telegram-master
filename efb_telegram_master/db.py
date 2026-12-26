# coding=utf-8

import datetime
import logging
import pickle
import time
import tempfile
import uuid
import copy
import threading
from contextlib import nullcontext, suppress
from enum import Enum
from functools import wraps
from typing import Any, Callable, Collection, Dict, Iterable, List, Optional, Protocol, Tuple, TYPE_CHECKING, Union

from peewee import (
    AutoField,
    BlobField,
    BooleanField,
    Case,
    CharField,
    CompositeKey,
    DatabaseProxy,
    DateTimeField,
    DoesNotExist,
    EnclosedNodeList,
    IntegerField,
    Model,
    PostgresqlDatabase,
    TextField,
    Tuple as SQLTuple,
    fn,
    chunked,
)
from playhouse.migrate import migrate

from .db_runtime import (
    SCHEMA_LOCK, DataDirectoryLock, connection_scope, current_schema, postgresql_database, sqlite_database,
)
from telegram import Message
from typing_extensions import TypedDict

from ehforwarderbot import Message as EFBMessage
from ehforwarderbot import utils, Channel, coordinator, MsgType
from ehforwarderbot.message import Substitutions, MessageCommands, MessageAttribute
from ehforwarderbot.types import ModuleID, ChatID, MessageID, ReactionName, Reactions
from .chat_object_cache import ChatObjectCacheManager
from .message import ETMMsg
from .msg_type import TGMsgType
from .aggregate import (
    AggregatePayload, MemberEvent, MemberStatus, SourceMember, apply_member_event, member_identity, member_message,
    shown_media,
)
from .queued_log import MESSAGE_PART_VENDOR_KEY, REPLY_TO_VENDOR_KEY, message_part, reply_to
from .utils import TelegramChatID, EFBChannelChatIDStr, TgChatMsgIDStr, message_id_to_str, \
    chat_id_to_str, OldMsgID, chat_id_str_to_id, TelegramMessageID, TelegramTopicID, message_id_str_to_id, quote_text_key

if TYPE_CHECKING:
    from . import TelegramChannel
    from .chat import ETMChatMember, ETMChatType

database = DatabaseProxy()


def replace_nul(text: str) -> str:
    """PostgreSQL text cannot hold U+0000; store U+FFFD in its place, one for one."""
    return text.replace("\x00", "\ufffd")


class ContentTextField(TextField):
    """Message and chat text. On PostgreSQL, U+0000 is stored as U+FFFD; SQLite keeps it."""

    def db_value(self, value):
        value = super().db_value(value)
        if isinstance(value, str) and "\x00" in value:
            db = self.model._meta.database
            if isinstance(getattr(db, "obj", db), PostgresqlDatabase):
                return replace_nul(value)
        return value


class _SenderDefault(Enum):
    INHERIT = 0


class DatabaseMetrics(Protocol):
    """Metrics interface injected by the bot manager after construction."""

    def record_database_method_call(self, method: str, seconds: float, outcome: str) -> None:
        ...


def observe_database_method(method: str):
    """Measure one public database operation with a statically bounded method label."""
    def decorate(call: Callable):
        @wraps(call)
        def wrapped(manager: 'DatabaseManager', *args, **kwargs):
            started = time.perf_counter()
            outcome = "success"
            try:
                managed_db = getattr(manager, "_managed_database", None)
                scope = connection_scope(managed_db) if managed_db is not None and method != "stop_worker" else nullcontext()
                with scope:
                    return call(manager, *args, **kwargs)
            except Exception:
                outcome = "failure"
                raise
            finally:
                metrics = getattr(manager, "_metrics", None)
                if metrics is not None:
                    try:
                        metrics.record_database_method_call(method, time.perf_counter() - started, outcome)
                    except Exception:
                        manager.logger.exception("Unable to record database method metric: %s", method)

        return wrapped

    return decorate

PickledDict = TypedDict('PickledDict', {
    "file_bot_id": str,
    "telegram_sender_name": str,
    "target": TgChatMsgIDStr,
    "target_source": Tuple[str, str],
    "is_system": bool,
    "attributes": MessageAttribute,
    "commands": MessageCommands,
    "message_part": Dict[str, Any],
    "reply_to": str,
    "substitutions": Dict[Tuple[int, int], EFBChannelChatIDStr],
    "reactions": Dict[ReactionName, Collection[EFBChannelChatIDStr]]
}, total=False)
"""
Dict entries for ``pickle`` field of ``msglog`` log.

- ``target``: ``master_msg_id`` of the target message
- ``is_system``
- ``attributes``
- ``commands``
- ``message_part``: which part of a split message this is
- ``reply_to``: ``slave_message_id`` of the message this one quotes in its text, in the same slave chat
- ``substitutions``: ``Dict[Tuple[int, int], SlaveChatID]``
- ``reactions``: ``Dict[str, Collection[SlaveChatID]]``
"""


class BaseModel(Model):
    class Meta:
        database = database


class TopicAssoc(BaseModel):
    id = AutoField()
    topic_chat_id = TextField()
    message_thread_id = TextField()
    slave_uid = TextField()


class ChatAssoc(BaseModel):
    master_uid = TextField()
    slave_uid = TextField()


class MsgLog(BaseModel):
    master_msg_id = TextField(unique=True, primary_key=True)
    """Message ID from Telegram."""
    master_msg_id_alt = TextField(null=True)
    """Editable message ID from Telegram if ``master_msg_id`` is not editable
    and a separate one is sent.
    """
    slave_message_id = TextField()
    """Message from slave channel."""
    text = ContentTextField()
    """Text in the message."""
    slave_origin_uid = TextField()
    """Channel + chat ID of chat the message is sent to."""
    slave_origin_display_name = TextField(null=True)
    """Deprecated."""
    slave_member_uid = TextField(null=True)
    """Module + chat ID of the user that sent the message in slave channel.
    Can be ``blueset.telegram __self__``."""
    slave_member_display_name = TextField(null=True)
    """Deprecated."""
    media_type = TextField(null=True)
    """Message type in Telegram."""
    mime = TextField(null=True)
    """MIME type of attachment."""
    file_id = TextField(null=True)
    """File ID of attachment in Telegram."""
    file_unique_id = TextField(null=True)
    """Unique file ID of attachment in Telegram."""
    msg_type = TextField()
    """Message type in EFB framework."""
    pickle = BlobField(null=True)
    """Miscellaneous data serialized with ``pickle``, per spec in
    ``DatabaseManager.pickle_misc_msg()``.
    """
    sent_to = TextField()
    """Module ID of the message sent to."""
    master_message_thread_id = TextField(null=True)
    """Telegram topic ID retained from historical message logs."""
    sender_bot_id = TextField(null=True)
    """Telegram bot user ID that sent this message. NULL means the main bot."""
    time = DateTimeField(default=datetime.datetime.now, null=True)
    """Time of the message sent."""

    def _misc(self) -> dict[str, Any]:
        """Decoded ``pickle``, kept on this row object until ``pickle`` is assigned a new value."""
        raw = self.pickle
        cached = self.__dict__.get("_misc_cache")
        if cached is None or cached[0] is not raw:
            cached = (raw, pickle.loads(bytes(raw)) if raw else {})
            self.__dict__["_misc_cache"] = cached
        return cached[1]

    @property
    def file_bot_id(self) -> Optional[str]:
        """Bot that can acquire file_id, including legacy author-owned IDs."""
        return self._misc().get("file_bot_id", self.sender_bot_id)

    @property
    def aggregate(self) -> Optional[AggregatePayload]:
        aggregate = self._misc().get("aggregate")
        if aggregate is not None and aggregate.get("format_version") != 1:
            raise ValueError("Unsupported live aggregate format.")
        return aggregate

    @property
    def source_member(self) -> Optional[SourceMember]:
        return self._misc().get("source_member")

    @property
    def filled(self) -> bool:
        """Whether this was a text message until its missing picture was put into it."""
        return self._misc().get("filled", False)

    def build_source_member(self, member: SourceMember, chat_manager: ChatObjectCacheManager) -> ETMMsg:
        """Restore a selected real source without treating the container as a source."""
        def restore_chat(identity):
            module_id, chat_id, group_id = chat_id_str_to_id(chat_id_to_str(chat=identity))
            if group_id:
                return chat_manager.get_chat_member(module_id, group_id, chat_id, build_dummy=True)
            return chat_manager.get_chat(module_id, chat_id, build_dummy=True)

        msg = member_message(member)
        msg.chat = restore_chat(msg.chat)
        msg.author = restore_chat(msg.author)
        msg.sender_bot_id = self.sender_bot_id
        if msg.target:
            msg.target.chat = restore_chat(msg.target.chat)
        if msg.substitutions:
            msg.substitutions = Substitutions({key: restore_chat(chat) for key, chat in msg.substitutions.items()})
        if msg.reactions:
            msg.reactions = {key: [restore_chat(chat) for chat in chats] for key, chats in msg.reactions.items()}
        return msg

    def build_etm_msg(self, chat_manager: ChatObjectCacheManager,
                      recur: bool = True) -> ETMMsg:
        if self.aggregate is not None:
            raise ValueError("Select a source member before restoring a live aggregate.")
        c_module, c_id, _ = chat_id_str_to_id(EFBChannelChatIDStr(self.slave_origin_uid))
        assert self.slave_member_uid is not None
        a_module, a_id, a_grp = chat_id_str_to_id(EFBChannelChatIDStr(self.slave_member_uid))
        chat: 'ETMChatType' = chat_manager.get_chat(c_module, c_id, build_dummy=True)
        author: 'ETMChatMember' = chat_manager.get_chat_member(a_module, a_grp, a_id, build_dummy=True)  # type: ignore
        msg = ETMMsg(
            uid=MessageID(self.slave_message_id),
            chat=chat,
            author=author,
            text=self.text,
            type=MsgType(self.msg_type),
            type_telegram=TGMsgType(self.media_type),
            mime=self.mime or None,
            file_id=self.file_id or None,
        )
        msg.sender_bot_id = self.sender_bot_id
        with suppress(NameError):
            to_module = coordinator.get_module_by_id(ModuleID(self.sent_to))
            if isinstance(to_module, Channel):
                msg.deliver_to = to_module

        # - ``target``: ``master_msg_id`` of the target message
        # - ``is_system``
        # - ``attributes``
        # - ``commands``
        # - ``substitutions``: ``Dict[Tuple[int, int], SlaveChatID]``
        # - ``reactions``: ``Dict[str, Collection[SlaveChatID]]``
        if self.pickle:
            pickle_data = bytes(self.pickle) if isinstance(self.pickle, memoryview) else self.pickle
            misc_data: PickledDict = pickle.loads(pickle_data)

            msg.file_bot_id = misc_data.get('file_bot_id')
            if 'target' in misc_data and recur:
                with connection_scope(self._meta.database):
                    target_row = self.get_or_none(MsgLog.master_msg_id == misc_data['target'])
                if target_row:
                    if target_row.aggregate:
                        target_identity = misc_data.get("target_source")
                        member = next((child for child in target_row.aggregate["children"]
                                       if member_identity(child) == target_identity), None)
                        if member is not None:
                            msg.target = target_row.build_source_member(member, chat_manager)
                    else:
                        msg.target = target_row.build_etm_msg(chat_manager, recur=False)
            if 'is_system' in misc_data:
                msg.is_system = misc_data['is_system']
            if 'attributes' in misc_data:
                msg.attributes = misc_data['attributes']
            if 'commands' in misc_data:
                msg.commands = misc_data['commands']
            if 'message_part' in misc_data:
                msg.vendor_specific = {MESSAGE_PART_VENDOR_KEY: misc_data['message_part']}
            if 'reply_to' in misc_data:
                msg.vendor_specific = {**(msg.vendor_specific or {}), REPLY_TO_VENDOR_KEY: misc_data['reply_to']}
            if 'substitutions' in misc_data:
                subs = Substitutions({})
                for sk, sv in misc_data['substitutions'].items():
                    module_id, chat_id, group_id = chat_id_str_to_id(sv)
                    if group_id:
                        subs[sk] = chat_manager.get_chat_member(module_id, group_id, chat_id, build_dummy=True)
                    else:
                        subs[sk] = chat_manager.get_chat(module_id, chat_id, build_dummy=True)
                msg.substitutions = subs
            if 'reactions' in misc_data:
                reactions: Dict[ReactionName, List[ETMChatMember]] = {}
                for rk, rv in misc_data['reactions'].items():
                    reactions[rk] = []
                    for idx in rv:
                        module_id, chat_id, group_id = chat_id_str_to_id(idx)
                        reactions[rk].append(chat_manager.get_chat_member(module_id, group_id, chat_id, build_dummy=True))  # type: ignore
                msg.reactions = reactions
        return msg


class MsgLogMember(BaseModel):
    master_msg_id = TextField()
    slave_origin_uid = TextField()
    slave_message_id = TextField()

    class Meta:
        primary_key = CompositeKey("master_msg_id", "slave_origin_uid", "slave_message_id")
        indexes = ((("slave_origin_uid", "slave_message_id"), False),)


class HistoryMigrationEntry(BaseModel):
    id = AutoField()
    slave_chat_id = TextField()
    target_chat_id = TextField()
    message_thread_id = TextField(null=True)
    source_master_msg_id = TextField()
    formatted_text = ContentTextField(null=True)
    media_type = TextField(null=True)
    source_time = DateTimeField(null=True)
    received_time = DateTimeField(null=True)
    position = IntegerField()
    created_at = DateTimeField(default=datetime.datetime.now)
    generation = TextField(null=True)

    @property
    def ownership_key(self) -> str:
        return f"{self.generation or 'legacy'}:{self.id}"

    class Meta:
        indexes = (
            (("slave_chat_id", "target_chat_id", "message_thread_id", "position"), False),
        )


class HistoryMigrationTarget(BaseModel):
    slave_chat_id = TextField()
    target_chat_id = TextField()
    message_thread_id = TextField(default="")
    generation = TextField()

    class Meta:
        indexes = ((("slave_chat_id", "target_chat_id", "message_thread_id"), True),)


class TopicIconCache(BaseModel):
    """Custom emoji generated from avatars by earlier releases; existing rows are only read."""
    avatar_hash = TextField(primary_key=True)
    custom_emoji_id = TextField()
    sticker_set_name = TextField()
    created_at = DateTimeField(default=datetime.datetime.now)
    updated_at = DateTimeField(default=datetime.datetime.now)


class UserEmojiCache(BaseModel):
    """Custom emoji generated for slave users."""
    cache_key = TextField(primary_key=True)
    custom_emoji_id = TextField()
    sticker_set_name = TextField()
    created_at = DateTimeField(default=datetime.datetime.now)
    updated_at = DateTimeField(default=datetime.datetime.now)
    avatar_hash = TextField(null=True)
    """Fingerprint of the avatar the emoji was made from; empty for emoji made by earlier releases."""


class QQStickerCache(BaseModel):
    """QQ sticker pictures seen by the bridge, by the SHA-256 of the picture."""
    digest = TextField(primary_key=True)
    """The SHA-256, or the QQ ID (32 characters) of a sticker in the pack of its shop series."""
    file_id = TextField(null=True)
    """File ID of the sticker in its set; empty while it is in no set."""
    sticker_set_name = TextField(null=True)
    created_at = DateTimeField(default=datetime.datetime.now)
    sent_without_set = BooleanField(null=True)
    """True while the sticker was only sent without a set; the next copy adds it to one. A row with
    neither this nor a file ID is a picture that could not become a sticker."""


class SlaveChatInfo(BaseModel):
    slave_channel_id = TextField()
    slave_channel_emoji = CharField()
    slave_chat_uid = TextField()
    slave_chat_group_id = TextField(null=True)
    slave_chat_name = ContentTextField()
    slave_chat_alias = ContentTextField(null=True)
    slave_chat_type = CharField()
    text_aggregation_enabled = BooleanField(null=True)
    pickle = BlobField(null=True)
    applied_group_photo = TextField(null=True)
    """Telegram group ID and digest of the chat picture last set as its photo."""
    applied_topic_name = ContentTextField(null=True)
    """Forum group ID, thread ID and the name last given to the chat's topic."""
    applied_topic_photo = TextField(null=True)
    """Forum group ID, thread ID and digest of the chat picture last posted in the chat's topic."""
    applied_topic_pin = TextField(null=True)
    """Forum group ID, thread ID and message ID of the post last pinned in the chat's topic."""


class DatabaseManager:
    logger = logging.getLogger(__name__)
    FAIL_FLAG = '__fail__'
    _LEGACY_OUTBOUND_TABLES = ("outbound_workflow", "outbound_task")
    _LEGACY_OUTBOUND_STATES = (
        "waiting_dependency",
        "queued",
        "leased",
        "in_flight",
        "sent_pending_log",
        "completed",
        "skipped",
        "dead",
    )
    # Chat and topic links, read on every message and written only by the methods below.
    # Loading and dropping take one lock, so a load that read the old rows cannot outlive the drop.
    _assoc_lock = threading.Lock()
    _assoc_cache: tuple[dict[str, list[str]], dict[str, list[str]], dict[tuple[str, str | None], str]] | None = None

    def __init__(self, channel: 'TelegramChannel'):
        self._metrics: Optional[DatabaseMetrics] = None
        self._chat_settings_lock = threading.RLock()
        self._text_aggregation_overrides: Dict[Tuple[str, str], bool] = {}
        base_path = utils.get_data_path(channel.channel_id)
        self._base_path = base_path

        self.logger.debug("Loading database...")
        db_config = channel.config.get('database', {})
        db_type = db_config.get('type', 'sqlite')

        if db_type == 'postgresql':
            from playhouse.migrate import PostgresqlMigrator
            actual_db = postgresql_database(db_config)
            self._migrator_cls = PostgresqlMigrator
            self._is_sqlite = False
        elif db_type == 'sqlite':
            from playhouse.migrate import SqliteMigrator
            actual_db = sqlite_database(base_path / 'tgdata.db', db_config)
            self._migrator_cls = SqliteMigrator
            self._is_sqlite = True
        else:
            raise ValueError(f"Unknown database type: {db_type!r}")

        self._data_lock = DataDirectoryLock(base_path)
        self._managed_database = actual_db
        database.initialize(actual_db)
        try:
            from .migrate_db import validate_runtime_cutover, validate_runtime_queue

            # SQLite must be checked before opening it (opening can create a new file).
            if self._is_sqlite:
                validate_runtime_cutover(base_path, None)
            with connection_scope(actual_db):
                with actual_db.atomic(*(("IMMEDIATE",) if self._is_sqlite else ())):
                    if not self._is_sqlite:
                        actual_db.execute_sql("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
                        validate_runtime_cutover(base_path, actual_db)
                        validate_runtime_queue(base_path, actual_db)
                    self._create_missing_tables()
                    self._check_and_run_migrations()
                    if not self._is_sqlite:
                        # The outbound queue uses the same PostgreSQL schema.
                        from .outbound import create_postgresql_queue_tables
                        create_postgresql_queue_tables(actual_db.execute_sql)
                self._text_aggregation_overrides = {
                    (row.slave_channel_id, row.slave_chat_uid): bool(row.text_aggregation_enabled)
                    for row in SlaveChatInfo.select(
                        SlaveChatInfo.slave_channel_id, SlaveChatInfo.slave_chat_uid,
                        SlaveChatInfo.text_aggregation_enabled
                    ).where(SlaveChatInfo.slave_chat_group_id.is_null() &
                            SlaveChatInfo.text_aggregation_enabled.is_null(False))
                }
                self._assoc_links()
                self._reclaim_inactive_history_at_startup()
                self._observe_legacy_outbound_rows()
        except BaseException:
            actual_db.close_all()
            self._data_lock.close()
            raise
        self.logger.debug("Database schema ready; startup never imports SQLite data.")

    def _assoc_links(self):
        """Return (slaves by master, masters by slave, newest thread by (slave, forum) and by (slave, None))."""
        with self._assoc_lock:
            if self._assoc_cache is not None:
                return self._assoc_cache
            slaves: dict[str, list[str]] = {}
            masters: dict[str, list[str]] = {}
            threads: dict[tuple[str, str | None], str] = {}
            for row in ChatAssoc.select(ChatAssoc.master_uid, ChatAssoc.slave_uid).order_by(ChatAssoc.id):
                slaves.setdefault(row.master_uid, []).append(row.slave_uid)
                masters.setdefault(row.slave_uid, []).append(row.master_uid)
            for row in TopicAssoc.select(TopicAssoc.topic_chat_id, TopicAssoc.message_thread_id,
                                         TopicAssoc.slave_uid).order_by(TopicAssoc.id):
                threads[(row.slave_uid, row.topic_chat_id)] = threads[(row.slave_uid, None)] = row.message_thread_id
            self._assoc_cache = (slaves, masters, threads)
            return self._assoc_cache

    def _drop_assoc_links(self) -> None:
        """Forget the cached links after a write has committed (or failed), so the next read reloads them."""
        with self._assoc_lock:
            self._assoc_cache = None

    def set_metrics(self, metrics: DatabaseMetrics) -> None:
        """Attach the metrics recorder created after the database manager."""
        self._metrics = metrics

    @observe_database_method("stop_worker")
    def stop_worker(self):
        current_db = getattr(self, "_managed_database", database.obj)
        try:
            close_all = getattr(current_db, "close_all", None)
            if callable(close_all):
                close_all()
            else:
                current_db.close()
        finally:
            data_lock = getattr(self, "_data_lock", None)
            if data_lock is not None:
                data_lock.close()

    @staticmethod
    def _create():
        """
        Initializing tables.
        """
        database.create_tables([
            ChatAssoc, MsgLog, MsgLogMember, SlaveChatInfo, TopicAssoc, HistoryMigrationEntry, HistoryMigrationTarget,
            UserEmojiCache, QQStickerCache,
        ])

    @staticmethod
    def _create_missing_tables():
        """Create tables introduced after the original schema without touching existing data."""
        database.create_tables([
            ChatAssoc, MsgLog, MsgLogMember, SlaveChatInfo, TopicAssoc, HistoryMigrationEntry, HistoryMigrationTarget,
            UserEmojiCache, QQStickerCache,
        ], safe=True)

    def _check_and_run_migrations(self):
        """Upgrade missing nullable columns independently, then add lookup indexes.

        The caller holds the schema transaction. Unlike a version cascade, this
        also handles partially upgraded historic databases without duplicate DDL.
        """
        migrator = self._migrator_cls(database.obj)
        schema = current_schema(database.obj)
        for model in (MsgLog, SlaveChatInfo, HistoryMigrationEntry, UserEmojiCache, QQStickerCache):
            columns = {column.name for column in database.get_columns(model._meta.table_name, schema=schema)}
            for field in model._meta.sorted_fields:
                if field.null and field.column_name not in columns:
                    migrate(migrator.add_column(model._meta.table_name, field.column_name, field))
        self._create_lookup_indexes(database.obj)
        self._create_unique_association_indexes()

    def _create_unique_association_indexes(self):
        """Keep one row per chat and per topic, then enforce it with unique indexes.

        Duplicates are removed first: the oldest row wins for a chat link
        (outbound routing reads it first) and the newest for a topic (inbound
        routing reads it first). Only the bot's own startup does this, so the
        offline import never creates these indexes.
        """
        for model, key, keep, index, columns in (
            (ChatAssoc, (ChatAssoc.slave_uid,), fn.MIN, "chatassoc_slave_unique", "slave_uid"),
            (TopicAssoc, (TopicAssoc.topic_chat_id, TopicAssoc.message_thread_id), fn.MAX,
             "topicassoc_topic_unique", "topic_chat_id, message_thread_id"),
        ):
            kept = model.select(keep(model.id)).group_by(*key)
            deleted = model.delete().where(model.id.not_in(kept)).execute()
            if deleted:
                self.logger.warning("Removed %d duplicate rows from %s.", deleted, model._meta.table_name)
            database.obj.execute_sql(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {index} ON {model._meta.table_name} ({columns})")

    @staticmethod
    def _create_lookup_indexes(db):
        time_order = "time DESC NULLS LAST" if isinstance(db, PostgresqlDatabase) else "time DESC"
        for name, table, columns in (
            ("msglog_slave_lookup", "msglog", f"slave_origin_uid, slave_message_id, {time_order}"),
            ("msglog_chat_time", "msglog", f"slave_origin_uid, {time_order}"),
            ("msglog_history_seek", "msglog", "slave_origin_uid, time, master_msg_id"),
            ("history_generation_id", "historymigrationentry", "generation, id"),
            ("history_generation_position", "historymigrationentry", "generation, position, id"),
            ("history_target_generation_position", "historymigrationentry", "slave_chat_id, target_chat_id, message_thread_id, generation, position, id"),
            ("history_target_cleanup", "historymigrationentry", "slave_chat_id, target_chat_id, message_thread_id, id"),
            ("msglog_master_alt", "msglog", "master_msg_id_alt"),
            ("chatassoc_slave_lookup", "chatassoc", "slave_uid"),
            ("chatassoc_master_lookup", "chatassoc", "master_uid"),
            ("topicassoc_slave_lookup", "topicassoc", "slave_uid, topic_chat_id"),
            ("topicassoc_topic_lookup", "topicassoc", "topic_chat_id, message_thread_id"),
            ("slavechatinfo_identity_lookup", "slavechatinfo", "slave_channel_id, slave_chat_uid, slave_chat_group_id"),
        ):
            db.execute_sql(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({columns})")

    def _observe_legacy_outbound_rows(self) -> None:
        """Report retained workflow rows without loading or changing them."""
        table_names = set(database.get_tables(schema=current_schema(database.obj)))
        workflow_table, task_table = self._LEGACY_OUTBOUND_TABLES
        workflow_count = 0
        task_count = 0
        state_counts = {state: 0 for state in self._LEGACY_OUTBOUND_STATES}

        if workflow_table in table_names:
            workflow_count = int(
                database.execute_sql(f'SELECT COUNT(*) FROM "{workflow_table}"').fetchone()[0]
            )
        if task_table in table_names:
            task_rows = database.execute_sql(
                f'SELECT state, COUNT(*) FROM "{task_table}" GROUP BY state'
            ).fetchall()
            for state, count in task_rows:
                if state in state_counts:
                    state_counts[state] = int(count)
            task_count = sum(int(count) for _state, count in task_rows)

        if workflow_count or task_count:
            state_summary = ", ".join(
                f"{state}={state_counts[state]}" for state in self._LEGACY_OUTBOUND_STATES
            )
            self.logger.warning(
                "Retained legacy outbound rows: workflows=%d tasks=%d %s",
                workflow_count,
                task_count,
                state_summary,
            )

    def read_custom_emoji_rows(self) -> dict[str, list[tuple[str, str, object, str | None, str | None]]]:
        """Read every ``(key, custom_emoji_id, updated_at, sticker_set_name, avatar_hash)`` row of the emoji tables.

        Missing tables, and tables that lack the expected columns (logged once
        as a warning), yield an empty list. Timestamps are returned as stored
        (datetime, text or ``None``); the set name is ``None`` when the table has
        no such column, and the avatar fingerprint is ``None`` except in
        ``useremojicache``. Not on the metrics label allow-list: it runs once at startup.
        """
        with connection_scope(self._managed_database):
            schema = current_schema(database.obj)
            present = set(database.get_tables(schema=schema))
            rows: dict[str, list[tuple[str, str, object, str | None, str | None]]] = {}
            for model, key_column in ((TopicIconCache, "avatar_hash"), (UserEmojiCache, "cache_key")):
                table = model._meta.table_name
                rows[table] = []
                if table not in present:
                    continue
                columns = {column.name for column in database.get_columns(table, schema=schema)}
                if not {key_column, "custom_emoji_id", "updated_at"} <= columns:
                    self.logger.warning(
                        "Table %s does not have the expected emoji cache columns; ignoring its rows.", table)
                    continue
                set_name = "sticker_set_name" if "sticker_set_name" in columns else "NULL"
                # In topiciconcache the key column itself is called avatar_hash.
                avatar_hash = "avatar_hash" if model is UserEmojiCache and "avatar_hash" in columns else "NULL"
                rows[table] = [
                    tuple(row) for row in database.execute_sql(
                        f"SELECT {key_column}, custom_emoji_id, updated_at, {set_name}, {avatar_hash} "
                        f"FROM {table}").fetchall()
                ]
            return rows

    def add_user_emoji_cache(self, cache_key: str, custom_emoji_id: str, sticker_set_name: str,
                             avatar_hash: str | None) -> tuple[str, str | None, str | None]:
        """Record a new user emoji and return the ``(id, set name, avatar fingerprint)`` now stored for ``cache_key``.

        An existing row is never modified: its values are returned unchanged.
        """
        with connection_scope(self._managed_database):
            now = datetime.datetime.now()
            UserEmojiCache.insert(
                cache_key=cache_key, custom_emoji_id=custom_emoji_id, sticker_set_name=sticker_set_name,
                created_at=now, updated_at=now, avatar_hash=avatar_hash,
            ).on_conflict_ignore().execute()
            row = UserEmojiCache.get(UserEmojiCache.cache_key == cache_key)
            return row.custom_emoji_id, row.sticker_set_name, row.avatar_hash

    def replace_user_emoji_cache(self, cache_key: str, custom_emoji_id: str, sticker_set_name: str,
                                 avatar_hash: str) -> None:
        """Point ``cache_key`` at the emoji made from a changed avatar, adding the row if there is none."""
        with connection_scope(self._managed_database):
            now = datetime.datetime.now()
            UserEmojiCache.insert(
                cache_key=cache_key, custom_emoji_id=custom_emoji_id, sticker_set_name=sticker_set_name,
                created_at=now, updated_at=now, avatar_hash=avatar_hash,
            ).on_conflict(
                conflict_target=[UserEmojiCache.cache_key],
                update={UserEmojiCache.custom_emoji_id: custom_emoji_id,
                        UserEmojiCache.sticker_set_name: sticker_set_name,
                        UserEmojiCache.avatar_hash: avatar_hash,
                        UserEmojiCache.updated_at: now},
            ).execute()

    def get_qq_sticker(self, digest: str) -> QQStickerCache | None:
        """The saved row of the QQ sticker picture ``digest``, or ``None`` if it was never seen."""
        with connection_scope(self._managed_database):
            return QQStickerCache.get_or_none(QQStickerCache.digest == digest)

    def add_qq_sticker(self, digest: str, file_id: str | None, sticker_set_name: str | None,
                       sent_without_set: bool | None = None) -> None:
        """Save the sticker made from the QQ picture ``digest``: in a set, sent without a set, or
        ``None`` when it could not be made."""
        with connection_scope(self._managed_database):
            QQStickerCache.insert(digest=digest, file_id=file_id, sticker_set_name=sticker_set_name,
                                  sent_without_set=sent_without_set, created_at=datetime.datetime.now(),
                                  ).on_conflict(conflict_target=[QQStickerCache.digest], update={
                                      QQStickerCache.file_id: file_id,
                                      QQStickerCache.sticker_set_name: sticker_set_name,
                                      QQStickerCache.sent_without_set: sent_without_set}).execute()

    def add_shop_stickers(self, file_ids: dict[str, str], sticker_set_name: str) -> None:
        """Save the stickers of a QQ shop series' pack by their QQ IDs, all of them or none."""
        with connection_scope(self._managed_database), database.atomic():
            for sticker, file_id in file_ids.items():
                self.add_qq_sticker(sticker, file_id, sticker_set_name)

    def qq_sticker_set_names(self) -> list[str]:
        """Names of the sticker sets that hold saved QQ stickers."""
        with connection_scope(self._managed_database):
            query = (QQStickerCache.select(QQStickerCache.sticker_set_name).distinct()
                     .where(QQStickerCache.sticker_set_name.is_null(False)))
            return [str(row.sticker_set_name) for row in query]

    @observe_database_method("add_chat_assoc")
    def add_chat_assoc(self, master_uid: EFBChannelChatIDStr,
                       slave_uid: EFBChannelChatIDStr,
                       multiple_slave: bool = False):
        """
        Add chat associations (chat links).
        One Master channel with many Slave channel.

        Args:
            master_uid (str): Master chat UID ("%(chat_id)s")
            slave_uid (str): Slave channel UID ("%(channel_id)s.%(chat_id)s")
            multiple_slave: Allow linking to multiple slave channels.
        """
        try:
            if not multiple_slave:
                self.remove_chat_assoc(master_uid=master_uid)
            self.remove_chat_assoc(slave_uid=slave_uid)
            return ChatAssoc.create(master_uid=master_uid, slave_uid=slave_uid)
        finally:
            self._drop_assoc_links()

    @observe_database_method("relink_forum_binding")
    def relink_forum_binding(self, master_uid: EFBChannelChatIDStr,
                              topic_chat_id: TelegramChatID, message_thread_id: TelegramTopicID,
                              slave_uid: EFBChannelChatIDStr):
        """Atomically move one remote chat into a newly-created forum topic."""
        try:
            with database.atomic():
                self.add_chat_assoc(master_uid, slave_uid, multiple_slave=True)
                self.add_topic_assoc(topic_chat_id, message_thread_id, slave_uid)
        finally:
            # After the commit or the rollback: a read during the transaction may have cached the old rows.
            self._drop_assoc_links()

    @observe_database_method("remove_chat_assoc")
    def remove_chat_assoc(self, master_uid: Optional[EFBChannelChatIDStr] = None,
                          slave_uid: Optional[EFBChannelChatIDStr] = None):
        """
        Remove chat associations (chat links).
        Only one parameter is to be provided.

        Args:
            master_uid (str): Master chat UID ("%(chat_id)s")
            slave_uid (str): Slave channel UID ("%(channel_id)s.%(chat_id)s")
        """
        try:
            if bool(master_uid) == bool(slave_uid):
                raise ValueError("Only one parameter is to be provided.")
            elif master_uid:
                slave_uids = [
                    row.slave_uid
                    for row in ChatAssoc.select(ChatAssoc.slave_uid).where(ChatAssoc.master_uid == master_uid)
                ]
                result = ChatAssoc.delete().where(ChatAssoc.master_uid == master_uid).execute()
                if slave_uids:
                    TopicAssoc.delete().where(TopicAssoc.slave_uid.in_(slave_uids)).execute()
                return result
            elif slave_uid:
                result = ChatAssoc.delete().where(ChatAssoc.slave_uid == slave_uid).execute()
                TopicAssoc.delete().where(TopicAssoc.slave_uid == slave_uid).execute()
                return result
        except DoesNotExist:
            return 0
        finally:
            self._drop_assoc_links()

    @observe_database_method("get_master_msg_id")
    def get_master_msg_id(self, message: EFBMessage, target_chat_id=None, topic=None) -> Optional[TgChatMsgIDStr]:
        """Get master message ID from a message object."""
        if target_chat_id is not None:
            resolved = self.resolve_source_member(str(chat_id_to_str(chat=message.chat)), str(message.uid),
                                                  str(target_chat_id), str(topic) if topic is not None else None)
            return TgChatMsgIDStr(resolved[0].master_msg_id) if resolved else None
        log: Optional[MsgLog] = MsgLog.get_or_none(
            MsgLog.slave_origin_uid == chat_id_to_str(chat=message.chat),
            MsgLog.slave_message_id == message.uid
        )
        if log:
            return TgChatMsgIDStr(log.master_msg_id)
        return None

    def pickle_misc_msg(self, message: EFBMessage, target_chat_id=None, topic=None) -> Optional[bytes]:
        """Pickle miscellaneous information of a message.

        Since 2.0.0b34, this would be a dict that reflects the following
        attributes of an ``EFBMessage``/``ETMMsg`` object.

        - ``target``: ``master_msg_id`` of the target message
        - ``telegram_sender_name``: full name of the Telegram sender, for messages sent from Telegram
        - ``is_system``
        - ``attributes``
        - ``commands``
        - ``substitutions``: ``Dict[Tuple[int, int], SlaveChatID]``
        - ``reactions``: ``Dict[str, Collection[SlaveChatID]]``
        """

        data: PickledDict = {}
        telegram_sender_name = getattr(message, "telegram_sender_name", None)
        if telegram_sender_name is not None:
            data["telegram_sender_name"] = telegram_sender_name
        file_bot_id = getattr(message, "file_bot_id", None)
        if file_bot_id is not None:
            data["file_bot_id"] = file_bot_id
        if message.is_system:
            data['is_system'] = message.is_system
        if message.attributes:
            data['attributes'] = message.attributes
        if message.commands:
            data['commands'] = message.commands
        if message.substitutions:
            data['substitutions'] = {
                k: chat_id_to_str(chat=v)
                for k, v in message.substitutions.items()
            }
        part = message_part(message)
        if part:
            data['message_part'] = part
        answered = reply_to(message)
        if answered:
            data['reply_to'] = answered
        if message.reactions:
            data['reactions'] = {
                k: tuple(chat_id_to_str(chat=i) for i in v)
                for k, v in message.reactions.items()
            }
        if message.target:
            target_id = self.get_master_msg_id(message.target, target_chat_id, topic)
            if target_id:
                data['target'] = target_id
                data['target_source'] = (str(chat_id_to_str(chat=message.target.chat)), str(message.target.uid))

        if data:
            return pickle.dumps(data)
        return None

    @observe_database_method("get_chat_assoc")
    def get_chat_assoc(self, master_uid: Optional[EFBChannelChatIDStr] = None,
                       slave_uid: Optional[EFBChannelChatIDStr] = None
                       ) -> List[EFBChannelChatIDStr]:
        """
        Get chat association (chat link) information.
        Only one parameter is to be provided.

        Args:
            master_uid (str): Master channel UID ("%(chat_id)s")
            slave_uid (str): Slave channel UID ("%(channel_id)s.%(chat_id)s")

        Returns:
            list: The counterpart ID.
        """
        if bool(master_uid) == bool(slave_uid):
            raise ValueError("Only one parameter is to be provided.")
        slaves, masters, _ = self._assoc_links()
        if master_uid:
            return [EFBChannelChatIDStr(i) for i in slaves.get(str(master_uid), ())]
        return [EFBChannelChatIDStr(i) for i in masters.get(str(slave_uid), ())]

    @observe_database_method("add_topic_assoc")
    def add_topic_assoc(self, topic_chat_id: TelegramChatID,
                       message_thread_id: TelegramTopicID,
                       slave_uid: EFBChannelChatIDStr, ):
        """
        Add topic associations (topic links).
        One Master channel with many Slave channel.

        Args:
            topic_chat_id (TelegramChatID): The topic group chat ID
            message_thread_id (EFBChannelChatIDStr): The topic thread ID
            slave_uid (EFBChannelChatIDStr): Slave channel UID ("%(channel_id)s.%(chat_id)s")
        """
        try:
            self.remove_topic_assoc(slave_uid=slave_uid)
            self.remove_topic_assoc(topic_chat_id=topic_chat_id, message_thread_id=TelegramTopicID(int(message_thread_id)))
            return TopicAssoc.create(topic_chat_id=topic_chat_id, message_thread_id=message_thread_id, slave_uid=slave_uid)
        finally:
            self._drop_assoc_links()

    @observe_database_method("get_topic_thread_id")
    def get_topic_thread_id(self, slave_uid: EFBChannelChatIDStr, topic_chat_id: Optional[TelegramChatID] = None) -> Optional[TelegramTopicID]:
        """
        Get topic association (topic link) information.
        Only one parameter is to be provided.

        Args:
            topic_chat_id (TelegramChatID): The topic UID
            slave_uid (EFBChannelChatIDStr): Slave channel UID ("%(channel_id)s.%(chat_id)s")

        Returns:
            The message thread_id
        """
        thread = self._assoc_links()[2].get((str(slave_uid), str(topic_chat_id) if topic_chat_id else None))
        return TelegramTopicID(int(thread)) if thread is not None else None

    @observe_database_method("get_topic_chat_id")
    def get_topic_chat_id(self, slave_uid: EFBChannelChatIDStr) -> TelegramChatID | None:
        """Get the forum chat that holds the newest topic of a slave chat, if any."""
        assoc = TopicAssoc.select(TopicAssoc.topic_chat_id).where(TopicAssoc.slave_uid == slave_uid)\
            .order_by(TopicAssoc.id.desc()).first()
        return TelegramChatID(int(assoc.topic_chat_id)) if assoc else None

    @observe_database_method("get_topic_slave")
    def get_topic_slave(self, topic_chat_id: TelegramChatID,
                        message_thread_id: Optional[TelegramTopicID] = None,
                        ) -> Optional[EFBChannelChatIDStr]:
        """
        Get topic association (topic link) information.
        Only one parameter is to be provided.

        Args:
            topic_chat_id (TelegramChatID): The topic chat UID
            message_thread_id (TelegramTopicID): The message thread ID

        Returns:
            Slave channel UID ("%(channel_id)s.%(chat_id)s")
        """
        try:
            if message_thread_id:
                return TopicAssoc.select(TopicAssoc.slave_uid)\
                    .where(TopicAssoc.message_thread_id == message_thread_id, TopicAssoc.topic_chat_id == topic_chat_id).first().slave_uid
            else:
                return TopicAssoc.select(TopicAssoc.slave_uid)\
                    .where(TopicAssoc.topic_chat_id == topic_chat_id).first().slave_uid
        except DoesNotExist:
            return None
        except AttributeError:
            return None

    @observe_database_method("get_topic_slaves")
    def get_topic_slaves(self, topic_chat_id: TelegramChatID) -> Optional[List[Tuple[EFBChannelChatIDStr, TelegramTopicID]]]:
        """
        Get topic association (topic link) information.
        Only one parameter is to be provided.

        Args:
            topic_chat_id (TelegramChatID): The topic UID

        Returns:
            List[Tuple[EFBChannelChatIDStr, TelegramTopicID]]: A list of tuples containing slave channel UID and message thread ID
        """
        try:
            query = TopicAssoc.select(TopicAssoc.slave_uid, TopicAssoc.message_thread_id)\
                .where(TopicAssoc.topic_chat_id == topic_chat_id).order_by(getattr(TopicAssoc, "id").desc())
            return [(EFBChannelChatIDStr(row.slave_uid), TelegramTopicID(int(row.message_thread_id))) for row in query]
        except DoesNotExist:
            return None
        except AttributeError:
            return None

    @observe_database_method("remove_topic_assoc")
    def remove_topic_assoc(self, topic_chat_id: Optional[TelegramChatID] = None,
                           message_thread_id: Optional[TelegramTopicID] = None,
                           slave_uid: Optional[EFBChannelChatIDStr] = None):
        """
        Remove topic association (topic link).

        Args:
            topic_chat_id (TelegramChatID): The topic group chat ID
            message_thread_id (EFBChannelChatIDStr): The topic thread ID
            slave_uid (EFBChannelChatIDStr): Slave channel UID ("%(channel_id)s.%(chat_id)s")
        """
        try:
            if bool(topic_chat_id and message_thread_id) == bool(slave_uid):
                raise ValueError("Please provide either topic_chat_id and message_thread_id or slave_uid.")
            elif topic_chat_id and message_thread_id:
                return TopicAssoc.delete().where(
                    (TopicAssoc.topic_chat_id == str(topic_chat_id)) &
                    (TopicAssoc.message_thread_id == str(message_thread_id))
                ).execute()
            elif slave_uid:
                return TopicAssoc.delete().where(TopicAssoc.slave_uid == slave_uid).execute()
        except DoesNotExist:
            return 0
        finally:
            self._drop_assoc_links()

    @observe_database_method("add_or_update_message_log")
    def add_or_update_message_log(self,
                                  msg: ETMMsg,
                                  master_message: Message,
                                  old_message_id: Optional[OldMsgID] = None,
                                  sender_bot_id: Union[str, None, _SenderDefault] = _SenderDefault.INHERIT):
        """Inherit an omitted sender from msg; explicit None identifies main."""
        if sender_bot_id is _SenderDefault.INHERIT:
            sender_bot_id = msg.sender_bot_id
        sent_message_id = message_id_to_str(
            TelegramChatID(master_message.chat_id), TelegramMessageID(master_message.message_id)
        )
        master_msg_id = sent_message_id
        master_msg_id_alt = None
        self.logger.debug("[%s] Received message logging request of %s", master_msg_id, msg.uid)

        row: Optional[MsgLog] = None
        if old_message_id is not None:
            old_message_id_str = message_id_to_str(*old_message_id)
            row = MsgLog.get_or_none(
                (MsgLog.master_msg_id == old_message_id_str) |
                (MsgLog.master_msg_id_alt == old_message_id_str)
            )
            if row is not None:
                master_msg_id = TgChatMsgIDStr(row.master_msg_id)
                master_msg_id_alt = (
                    sent_message_id if sent_message_id != master_msg_id else row.master_msg_id_alt
                )
            elif sent_message_id != old_message_id_str:
                self.logger.debug("[%s] Message has an old ID: %s", sent_message_id, old_message_id_str)
                master_msg_id, master_msg_id_alt = old_message_id_str, sent_message_id

        if row is None:
            row = MsgLog.get_or_none(MsgLog.master_msg_id == master_msg_id)
        existing = row is not None
        if existing:
            self.logger.debug("[%s] Message record is found in database, update it", master_msg_id)
        else:
            row = MsgLog()
            self.logger.debug("[%s] Message record is not found in database, insert it", master_msg_id)

        assert row is not None
        if existing and row.aggregate is not None:
            raise ValueError("Live aggregates must be finalized with their source members.")
        # In an ordinary group a reply carries the first message of its reply chain here, not a topic.
        topic = master_message.message_thread_id if getattr(master_message, "is_topic_message", False) else None
        values = {
            "master_msg_id": master_msg_id,
            "master_msg_id_alt": master_msg_id_alt,
            "text": msg.text,
            "slave_origin_uid": chat_id_to_str(chat=msg.chat),
            "slave_member_uid": chat_id_to_str(chat=msg.author),
            "msg_type": msg.type.name,
            "sent_to": msg.deliver_to.channel_id,
            "slave_message_id": msg.uid or f"{self.FAIL_FLAG}.{time.time()}",
            "media_type": msg.type_telegram.value,
            "file_id": msg.file_id,
            "file_unique_id": msg.file_unique_id,
            "mime": msg.mime,
            "sender_bot_id": sender_bot_id,
            "pickle": self.pickle_misc_msg(msg, master_message.chat_id, topic),
        }
        if topic is not None:
            values["master_message_thread_id"] = str(topic)
        if existing:
            changed = {
                name: value for name, value in values.items()
                if getattr(row, name) != value
            }
            for name, value in changed.items():
                setattr(row, name, value)
            if changed:
                result = row.save(only=[MsgLog._meta.fields[name] for name in changed])
            else:
                result = 0
        else:
            for name, value in values.items():
                setattr(row, name, value)
            result = row.save(force_insert=True)
        self.logger.debug("[%s] Database insert/update outcome: %s", master_msg_id, result)

    @staticmethod
    def _locked_message_log(master_msg_id: str, *, include_alt: bool = False) -> Optional[MsgLog]:
        condition = MsgLog.master_msg_id == master_msg_id
        if include_alt:
            condition |= MsgLog.master_msg_id_alt == master_msg_id
        query = MsgLog.select().where(condition)
        if isinstance(database.obj, PostgresqlDatabase):
            query = query.for_update()
        return query.first()

    @staticmethod
    def _add_member_mapping(master_msg_id: str, member: SourceMember) -> None:
        MsgLogMember.insert(master_msg_id=master_msg_id, slave_origin_uid=member["origin_uid"],
                            slave_message_id=member["source_id"]).on_conflict_ignore().execute()

    @observe_database_method("finalize_aggregate_message")
    def finalize_aggregate_message(self, master_message: Message, aggregate: AggregatePayload,
                                   sender_bot_id: Optional[str] = None, *,
                                   replaces: str | None = None, keep_replaced: bool = False) -> MsgLog:
        """Apply a durable receipt and its member mappings in one transaction.

        Presentation is the confirmed request snapshot. Newer source routing
        survives an older snapshot, including a replacement confirmed elsewhere.
        ``replaces`` is the ID of the message this one takes the place of: only its
        member entry stays, which leads from its ID to this message. With ``keep_replaced``
        that message stays in the chat, and changes of its members go to this one.
        """
        if aggregate["format_version"] != 1 or not aggregate["children"]:
            raise ValueError("A live aggregate requires format 1 and real source members.")
        identities = [member_identity(member) for member in aggregate["children"]]
        if len(set(identities)) != len(identities):
            raise ValueError("A source may occur only once in a live aggregate.")
        master_id = str(message_id_to_str(
            TelegramChatID(master_message.chat_id), TelegramMessageID(master_message.message_id)))
        with database.atomic(*(() if isinstance(database.obj, PostgresqlDatabase) else ("IMMEDIATE",))):
            row = self._locked_message_log(master_id)
            previous = row.aggregate if row else None
            if row and previous is None and not aggregate.get("caption"):  # Only a photo may become a container.
                raise ValueError("Cannot replace an independent message with a live aggregate.")
            if row is not None and previous and previous["revision"] >= aggregate["revision"]:
                return row
            if row and row.sender_bot_id != sender_bot_id:
                raise ValueError("A live aggregate retains its sending Bot.")
            saved = copy.deepcopy(aggregate)
            previous_members: Dict[Tuple[str, str], SourceMember] = {}
            if previous:
                previous_members = {member_identity(member): member for member in previous["children"]}
                if not set(previous_members).issubset(identities):
                    raise ValueError("Confirmed live members cannot disappear from a container.")
                for index, member in enumerate(saved["children"]):
                    old = previous_members.get(member_identity(member))
                    if old:
                        # Newer saved routing and removals survive an older receipt snapshot.
                        saved["children"][index] = apply_member_event(old, MemberEvent.RECEIPT, member).member
            first = saved["children"][0]
            first_insert = row is None
            if row is None:
                self.add_or_update_message_log(member_message(first), master_message, sender_bot_id=sender_bot_id)
                row = self._locked_message_log(master_id)
                assert row is not None
                row.time = first["received_time"]
            misc = pickle.loads(bytes(row.pickle)) if row.pickle else {}
            misc["aggregate"] = saved
            row.text = aggregate["confirmed_text"]
            columns = [MsgLog.pickle, MsgLog.text]
            picture = next((message for member in saved["children"]
                            if shown_media(member, message := member_message(member))), None)
            if picture:
                misc["file_bot_id"] = picture.file_bot_id
                row.msg_type, row.media_type = picture.type.name, picture.type_telegram.value
                row.file_id, row.mime = picture.file_id, picture.mime
                columns += [MsgLog.msg_type, MsgLog.media_type, MsgLog.file_id, MsgLog.mime]
            row.pickle = pickle.dumps(misc, protocol=5)
            if first_insert:
                columns.append(MsgLog.time)
            topic = getattr(master_message, "message_thread_id", None)
            if topic is not None:
                row.master_message_thread_id = str(topic)
                columns.append(MsgLog.master_message_thread_id)
            row.save(only=columns)
            new_members = [{"master_msg_id": master_id, "slave_origin_uid": member["origin_uid"],
                            "slave_message_id": member["source_id"]}
                           for member in saved["children"] if member_identity(member) not in previous_members]
            if new_members:
                MsgLogMember.insert_many(new_members).on_conflict_ignore().execute()
            kept = self._locked_message_log(replaces) if replaces and keep_replaced else None
            if kept and kept.aggregate:
                misc = kept._misc()
                for member in misc["aggregate"]["children"]:
                    member.update(status=MemberStatus.REDIRECTED, replacement_master_msg_id=master_id)
                kept.pickle = pickle.dumps(misc, protocol=5)
                kept.save(only=[MsgLog.pickle])
            elif replaces and not keep_replaced:
                self._add_member_mapping(replaces, first)
                MsgLog.delete().where(MsgLog.master_msg_id == replaces).execute()
            return row

    @observe_database_method("finalize_source_message")
    def finalize_source_message(self, msg: ETMMsg, master_message: Message, member: SourceMember,
                                sender_bot_id: Optional[str] = None,
                                old_message_id: Optional[OldMsgID] = None) -> MsgLog:
        """Finalize an independent source version while keeping normal command metadata."""
        if member_identity(member) != (str(chat_id_to_str(chat=msg.chat)), str(msg.uid)):
            raise ValueError("The output and saved source member must have the same identity.")
        master_id = str(message_id_to_str(
            TelegramChatID(master_message.chat_id), TelegramMessageID(master_message.message_id)))
        with database.atomic(*(() if isinstance(database.obj, PostgresqlDatabase) else ("IMMEDIATE",))):
            row = self._locked_message_log(master_id, include_alt=True)
            if row is None and old_message_id:
                row = self._locked_message_log(str(message_id_to_str(*old_message_id)), include_alt=True)
            saved_member = apply_member_event(row.source_member if row else None, MemberEvent.SOURCE_RECEIPT, member)
            if not saved_member.changed:
                assert row is not None
                return row
            if row is not None:
                old_message_id = message_id_str_to_id(TgChatMsgIDStr(row.master_msg_id))
            self.add_or_update_message_log(msg, master_message, old_message_id, sender_bot_id)
            row = self._locked_message_log(master_id, include_alt=True)
            if row is None and old_message_id:
                row = self._locked_message_log(str(message_id_to_str(*old_message_id)), include_alt=True)
            assert row is not None
            misc = pickle.loads(bytes(row.pickle)) if row.pickle else {}
            misc["source_member"] = saved_member.member
            row.pickle = pickle.dumps(misc, protocol=5)
            row.save()
            self._add_member_mapping(row.master_msg_id, member)
            return row

    @observe_database_method("finalize_member_redirect")
    def finalize_member_redirect(self, old_container_id: str, member: SourceMember, msg: ETMMsg,
                                 master_message: Message, sender_bot_id: Optional[str] = None) -> MsgLog:
        """Confirm replacement and routing together; old presentation changes on its own receipt."""
        with database.atomic(*(() if isinstance(database.obj, PostgresqlDatabase) else ("IMMEDIATE",))):
            old = self._locked_message_log(old_container_id)
            if not old or old.aggregate is None:
                raise ValueError("A member redirect requires its original live container.")
            aggregate = old.aggregate
            previous = next((child for child in aggregate["children"]
                             if member_identity(child) == member_identity(member)), None)
            if previous is None:
                raise ValueError("The source member does not belong to this container.")
            change = apply_member_event(previous, MemberEvent.REDIRECT, member)
            if not change.changed:
                replacement = self.get_msg_log(master_msg_id=previous["replacement_master_msg_id"])
                if replacement is None:
                    raise ValueError("The confirmed replacement is missing.")
                return replacement
            replacement = self.finalize_source_message(msg, master_message, member, sender_bot_id)
            redirected = change.member
            redirected["replacement_master_msg_id"] = replacement.master_msg_id
            aggregate["children"] = [redirected if member_identity(child) == member_identity(member) else child
                                     for child in aggregate["children"]]
            assert old.pickle is not None
            misc = pickle.loads(bytes(old.pickle))
            misc["aggregate"] = aggregate
            old.pickle = pickle.dumps(misc, protocol=5)
            old.save(only=[MsgLog.pickle])
            return replacement

    @observe_database_method("fill_text_message")
    def fill_text_message(self, master_msg_id: str, picture: ETMMsg, sender_bot_id: str | None) -> None:
        """Record the picture a text message was turned into; its text, members and other saved data stay."""
        with database.atomic(*(() if isinstance(database.obj, PostgresqlDatabase) else ("IMMEDIATE",))):
            row = self._locked_message_log(master_msg_id)
            assert row is not None
            misc = {**row._misc(), "filled": True}
            misc.pop("file_bot_id", None)
            if row.aggregate:
                misc["aggregate"] = {**row.aggregate, "caption": True, "revision": row.aggregate["revision"] + 1}
            row.pickle = pickle.dumps(misc, protocol=5)
            row.msg_type, row.media_type = picture.type.name, picture.type_telegram.value
            row.file_id, row.file_unique_id, row.mime = picture.file_id, picture.file_unique_id, picture.mime
            row.sender_bot_id = sender_bot_id
            row.save(only=[MsgLog.pickle, MsgLog.msg_type, MsgLog.media_type, MsgLog.file_id, MsgLog.file_unique_id,
                           MsgLog.mime, MsgLog.sender_bot_id])

    @observe_database_method("save_photo_reactions")
    def save_photo_reactions(self, master_msg_id: str, reactions: Reactions) -> None:
        """Save the reactions to a photo that others joined, for which it stays in the chat."""
        with database.atomic(*(() if isinstance(database.obj, PostgresqlDatabase) else ("IMMEDIATE",))):
            row = self._locked_message_log(master_msg_id)
            if row and row.aggregate and row.aggregate.get("caption"):
                row.pickle = pickle.dumps({**row._misc(), "reactions": {
                    name: tuple(chat_id_to_str(chat=member) for member in members)
                    for name, members in reactions.items() if members}}, protocol=5)
                row.save(only=[MsgLog.pickle])

    @observe_database_method("get_container_members")
    def get_container_members(self, master_msg_id: str) -> List[SourceMember]:
        row = self.get_msg_log(master_msg_id=master_msg_id)
        if row is None:
            return []
        if row.aggregate:
            return row.aggregate["children"]
        return [row.source_member] if row.source_member else []

    @observe_database_method("get_source_message_logs")
    def get_source_message_logs(self, origin_uid: str, source_id: str) -> List[MsgLog]:
        """Read saved source snapshots so status-only events can resolve their current destination."""
        return list(MsgLog.select().where(MsgLog.master_msg_id.in_(self._source_message_ids(origin_uid, source_id)))
            .order_by(MsgLog.time.desc(nulls="LAST")))

    @staticmethod
    def _source_message_ids(origin_uid: str, source_id: str):
        """Ids of the logs for one source message, found through the source indexes only.

        Matching both sources in one OR condition forces PostgreSQL to scan every log row,
        so each source is searched on its own and the ids are merged.
        """
        mapped = MsgLogMember.select(MsgLogMember.master_msg_id).where(
            (MsgLogMember.slave_origin_uid == origin_uid) & (MsgLogMember.slave_message_id == source_id))
        direct = MsgLog.select(MsgLog.master_msg_id).where(
            (MsgLog.slave_origin_uid == origin_uid) & (MsgLog.slave_message_id == source_id))
        return mapped | direct

    @observe_database_method("resolve_source_member")
    def resolve_source_member(self, slave_origin_uid: str, slave_msg_id: str, target_chat_id: str,
                              message_thread_id: Optional[str] = None) -> Optional[Tuple[MsgLog, Optional[SourceMember]]]:
        """Resolve the effective source in the current destination, never a replay output.

        Legacy independent messages return a None member and keep their ordinary
        restoration path. Ambiguous active mappings require explicit selection.
        """
        rows = MsgLog.select().where(MsgLog.master_msg_id.in_(self._source_message_ids(slave_origin_uid, slave_msg_id)))
        candidates = []
        topic = str(message_thread_id) if message_thread_id is not None else None
        for row in rows:
            if row.master_msg_id.rsplit(".", 1)[0] != str(target_chat_id) or row.master_message_thread_id != topic:
                continue
            aggregate = row.aggregate
            if aggregate:
                member = next((child for child in aggregate["children"]
                               if member_identity(child) == (slave_origin_uid, slave_msg_id)), None)
                if member is None or member["status"] == MemberStatus.REDIRECTED:
                    continue
            else:
                member = row.source_member
            candidates.append((row, member))
        if not candidates:
            return None
        newest_revision = max(member["source_revision"] if member else 0 for _, member in candidates)
        latest = [(row, member) for row, member in candidates
                  if (member["source_revision"] if member else 0) == newest_revision]
        if len(latest) > 1 and newest_revision:
            raise ValueError("Multiple effective outputs exist for this source and destination.")
        return max(latest, key=lambda pair: (pair[0].time or datetime.datetime.min, pair[0].master_msg_id))

    @observe_database_method("get_msg_log")
    def get_msg_log(self, master_msg_id: Optional[TgChatMsgIDStr] = None,
                    slave_msg_id: Optional[MessageID] = None,
                    slave_origin_uid: Optional[EFBChannelChatIDStr] = None,
                    *, include_managed_alt: bool = False) -> Optional[MsgLog]:
        """Get message log by message ID.

        Args:
            master_msg_id: Telegram message ID in string
            slave_msg_id: Slave message identifier in string
            slave_origin_uid: Slave chat identifier in string
            include_managed_alt: Resolve an independent source output's actual
                alternate Telegram ID when its canonical ID does not match, and
                the ID of a photo to the message that took its place.

        Returns:
            Optional[MsgLog]: The queried entry, None if not exist.
        """
        if (master_msg_id and (slave_msg_id or slave_origin_uid)) \
                or not (master_msg_id or (slave_msg_id or slave_origin_uid)):
            raise ValueError('master_msg_id and slave_msg_id is mutual exclusive')
        if not master_msg_id and not (slave_msg_id and slave_origin_uid):
            raise ValueError('slave_msg_id and slave_origin_uid must exists together.')
        try:
            if master_msg_id:
                row = MsgLog.select().where(MsgLog.master_msg_id == master_msg_id) \
                    .order_by(MsgLog.time.desc(nulls="LAST")).first()
                if row is not None or not include_managed_alt:
                    return row
                for alternate in MsgLog.select().where(MsgLog.master_msg_id_alt == master_msg_id) \
                        .order_by(MsgLog.time.desc(nulls="LAST")):
                    if alternate.source_member is not None:
                        return alternate
                replaced = MsgLogMember.get_or_none(MsgLogMember.master_msg_id == master_msg_id)
                chat_id = master_msg_id.rsplit(".", 1)[0]
                return next((row for row in self.get_source_message_logs(replaced.slave_origin_uid, replaced.slave_message_id)
                             if row.aggregate and row.master_msg_id.rsplit(".", 1)[0] == chat_id), None) if replaced else None
            else:
                return MsgLog.select().where((MsgLog.slave_message_id == slave_msg_id) &
                                             (MsgLog.slave_origin_uid == slave_origin_uid)
                                             ).order_by(MsgLog.time.desc(nulls="LAST")).first()
        except DoesNotExist:
            return None

    @observe_database_method("delete_msg_log")
    def delete_msg_log(self, master_msg_id: Optional[TgChatMsgIDStr] = None,
                       slave_msg_id: Optional[EFBChannelChatIDStr] = None,
                       slave_origin_uid: Optional[EFBChannelChatIDStr] = None):
        """Remove a message log by message ID.

        Args:
            master_msg_id: Telegram message ID in string
            slave_msg_id: Slave message identifier in string
            slave_origin_uid: Slave chat identifier in string
        """
        if (master_msg_id and (slave_msg_id or slave_origin_uid)) \
                or not (master_msg_id or (slave_msg_id or slave_origin_uid)):
            raise ValueError('master_msg_id and slave_msg_id is mutual exclusive')
        if not master_msg_id and not (slave_msg_id and slave_origin_uid):
            raise ValueError('slave_msg_id and slave_origin_uid must exists together.')
        try:
            if master_msg_id:
                MsgLog.delete().where(MsgLog.master_msg_id == master_msg_id).execute()
            else:
                MsgLog.delete().where((MsgLog.slave_message_id == slave_msg_id) &
                                      (MsgLog.slave_origin_uid == slave_origin_uid)
                                      ).execute()
        except DoesNotExist:
            return

    @observe_database_method("get_slave_chat_info")
    def get_slave_chat_info(self, slave_channel_id: Optional[ModuleID] = None,
                            slave_chat_uid: Optional[ChatID] = None,
                            slave_chat_group_id: Optional[ChatID] = None
                            ) -> Optional[SlaveChatInfo]:
        """
        Get cached slave chat info from database.

        Returns:
            SlaveChatInfo|None: The matching slave chat info, None if not exist.
        """
        if slave_channel_id is None or slave_chat_uid is None:
            raise ValueError("Both slave_channel_id and slave_chat_id should be provided.")
        try:
            return SlaveChatInfo.select() \
                .where((SlaveChatInfo.slave_channel_id == slave_channel_id) &
                       (SlaveChatInfo.slave_chat_uid == slave_chat_uid) &
                       (SlaveChatInfo.slave_chat_group_id == slave_chat_group_id)).first()
        except DoesNotExist:
            return None

    @observe_database_method("set_slave_chat_info")
    def set_slave_chat_info(self, chat_object: 'ETMChatType') -> SlaveChatInfo:
        """
        Insert or update slave chat info entry

        Args:
            chat_object (ETMChatType): Chat object for pickling

        Returns:
            SlaveChatInfo: The inserted or updated row
        """
        with self._chat_settings_lock:
            slave_channel_id = chat_object.module_id
            slave_channel_emoji = chat_object.channel_emoji
            slave_chat_uid = chat_object.uid
            slave_chat_name = chat_object.name
            slave_chat_alias = chat_object.alias
            slave_chat_type = chat_object.chat_type_name
            parent_chat: Optional['ETMChatType'] = getattr(chat_object, 'chat', None)
            slave_chat_group_id: Optional[ChatID]
            if parent_chat:
                slave_chat_group_id = parent_chat.uid
            else:
                slave_chat_group_id = None

            chat_info = self.get_slave_chat_info(slave_channel_id=slave_channel_id,
                                                 slave_chat_uid=slave_chat_uid,
                                                 slave_chat_group_id=slave_chat_group_id)
            if chat_info is not None:
                chat_info.slave_channel_emoji = slave_channel_emoji
                chat_info.slave_chat_name = slave_chat_name
                chat_info.slave_chat_alias = slave_chat_alias
                chat_info.slave_chat_type = slave_chat_type
                chat_info.pickle = chat_object.pickle
                chat_info.save(only=[SlaveChatInfo.slave_channel_emoji, SlaveChatInfo.slave_chat_name,
                                     SlaveChatInfo.slave_chat_alias, SlaveChatInfo.slave_chat_type, SlaveChatInfo.pickle])
                return chat_info
            else:
                return SlaveChatInfo.create(slave_channel_id=slave_channel_id,
                                            slave_channel_emoji=slave_channel_emoji,
                                            slave_chat_uid=slave_chat_uid,
                                            slave_chat_group_id=slave_chat_group_id,
                                            slave_chat_name=slave_chat_name,
                                            slave_chat_alias=slave_chat_alias,
                                            slave_chat_type=slave_chat_type,
                                            pickle=chat_object.pickle)

    @observe_database_method("delete_slave_chat_info")
    def delete_slave_chat_info(self, slave_channel_id: ModuleID, slave_chat_uid: ChatID, slave_chat_group_id: Optional[ChatID] = None):
        with self._chat_settings_lock:
            deleted = SlaveChatInfo.delete() \
                .where((SlaveChatInfo.slave_channel_id == slave_channel_id) &
                       (SlaveChatInfo.slave_chat_uid == slave_chat_uid) &
                       (SlaveChatInfo.slave_chat_group_id == slave_chat_group_id)).execute()
            if slave_chat_group_id is None:
                self._text_aggregation_overrides.pop((slave_channel_id, slave_chat_uid), None)
            return deleted

    def get_text_aggregation_override(self, channel_id: ModuleID, chat_id: ChatID) -> Optional[bool]:
        """Read the startup-loaded chat preference without a database query."""
        return self._text_aggregation_overrides.get((channel_id, chat_id))

    @observe_database_method("set_text_aggregation_override")
    def set_text_aggregation_override(self, chat: 'ETMChatType', enabled: Optional[bool]) -> None:
        """Persist a top-level chat preference before publishing it to message workers."""
        with self._chat_settings_lock:
            if self.get_slave_chat_info(chat.module_id, chat.uid) is None:
                self.set_slave_chat_info(chat)
            SlaveChatInfo.update(text_aggregation_enabled=enabled).where(
                (SlaveChatInfo.slave_channel_id == chat.module_id) &
                (SlaveChatInfo.slave_chat_uid == chat.uid) &
                SlaveChatInfo.slave_chat_group_id.is_null()
            ).execute()
            key = (chat.module_id, chat.uid)
            if enabled is None:
                self._text_aggregation_overrides.pop(key, None)
            else:
                self._text_aggregation_overrides[key] = enabled

    @observe_database_method("set_applied_group_photo")
    def set_applied_group_photo(self, chat: 'ETMChatType', applied: str) -> None:
        """Remember the group photo set for a top-level chat."""
        with self._chat_settings_lock:
            if self.get_slave_chat_info(chat.module_id, chat.uid) is None:
                self.set_slave_chat_info(chat)
            SlaveChatInfo.update(applied_group_photo=applied).where(
                (SlaveChatInfo.slave_channel_id == chat.module_id) &
                (SlaveChatInfo.slave_chat_uid == chat.uid) &
                SlaveChatInfo.slave_chat_group_id.is_null()
            ).execute()

    @observe_database_method("set_applied_topic_photo")
    def set_applied_topic_photo(self, chat: 'ETMChatType', applied: str) -> None:
        """Remember the picture posted in the topic of a top-level chat."""
        with self._chat_settings_lock:
            if self.get_slave_chat_info(chat.module_id, chat.uid) is None:
                self.set_slave_chat_info(chat)
            SlaveChatInfo.update(applied_topic_photo=applied).where(
                (SlaveChatInfo.slave_channel_id == chat.module_id) &
                (SlaveChatInfo.slave_chat_uid == chat.uid) &
                SlaveChatInfo.slave_chat_group_id.is_null()
            ).execute()

    @observe_database_method("set_applied_topic_pin")
    def set_applied_topic_pin(self, chat: 'ETMChatType', applied: str) -> None:
        """Remember the post pinned in the topic of a top-level chat."""
        with self._chat_settings_lock:
            if self.get_slave_chat_info(chat.module_id, chat.uid) is None:
                self.set_slave_chat_info(chat)
            SlaveChatInfo.update(applied_topic_pin=applied).where(
                (SlaveChatInfo.slave_channel_id == chat.module_id) &
                (SlaveChatInfo.slave_chat_uid == chat.uid) &
                SlaveChatInfo.slave_chat_group_id.is_null()
            ).execute()

    @observe_database_method("set_applied_topic_name")
    def set_applied_topic_name(self, chat: 'ETMChatType', applied: str) -> None:
        """Remember the topic name set for a top-level chat."""
        with self._chat_settings_lock:
            if self.get_slave_chat_info(chat.module_id, chat.uid) is None:
                self.set_slave_chat_info(chat)
            SlaveChatInfo.update(applied_topic_name=applied).where(
                (SlaveChatInfo.slave_channel_id == chat.module_id) &
                (SlaveChatInfo.slave_chat_uid == chat.uid) &
                SlaveChatInfo.slave_chat_group_id.is_null()
            ).execute()

    @observe_database_method("get_recent_slave_chats")
    def get_recent_slave_chats(self, master_chat_id: TelegramChatID, limit=5) -> List[EFBChannelChatIDStr]:
        query = MsgLog \
            .select(MsgLog.slave_origin_uid, fn.MAX(MsgLog.time)) \
            .where(MsgLog.master_msg_id.startswith("{}.".format(master_chat_id))) \
            .group_by(MsgLog.slave_origin_uid) \
            .order_by(fn.MAX(MsgLog.time).desc(nulls="LAST")) \
            .limit(limit)

        return [EFBChannelChatIDStr(i.slave_origin_uid) for i in query]

    @observe_database_method("get_last_message")
    def get_last_message(self, slave_chat_id: EFBChannelChatIDStr) -> Optional[MsgLog]:
        try:
            return MsgLog.select().where(
                MsgLog.slave_origin_uid == slave_chat_id
            ).order_by(MsgLog.time.desc(nulls="LAST")).limit(1).first()
        except DoesNotExist:
            return None

    @observe_database_method("find_quote_sources")
    def find_quote_sources(self, slave_origin_uid: EFBChannelChatIDStr, target_chat_id: TelegramChatID,
                           quote_body: str, since: datetime.datetime,
                           limit: int = 200) -> list[tuple[str, str, str | None, str | None]]:
        """Find the sources of recent messages in a chat whose text is a quoted text.

        Reads the newest ``limit`` messages of the chat since ``since`` (the chat-and-time index
        bounds the scan) and keeps those delivered to ``target_chat_id``. Independent messages match
        when their text equals ``quote_body``; a combined message that contains it is opened to look
        for the member with that text. Other messages that merely contain the text are ignored.
        Nothing is written.

        Returns:
            One ``(origin_uid, source_id, author_uid, author_name)`` per matching source, the author
            name only known for members of a combined message. Empty when a lookup is not bounded
            (more than 5 combined messages contain the text).
        """
        rows = MsgLog.select(MsgLog.master_msg_id, MsgLog.slave_origin_uid, MsgLog.slave_message_id,
                             MsgLog.slave_member_uid, MsgLog.text) \
            .where((MsgLog.slave_origin_uid == slave_origin_uid) & (MsgLog.time >= since)) \
            .order_by(MsgLog.time.desc(nulls="LAST")).limit(limit)
        found: dict[tuple[str, str], tuple[str, str, str | None, str | None]] = {}
        containers: list[str] = []
        for row in rows:
            if not row.master_msg_id.startswith(f"{target_chat_id}."):
                continue
            text = quote_text_key(row.text)
            if text == quote_body:
                identity = (row.slave_origin_uid, row.slave_message_id)
                found[identity] = (*identity, row.slave_member_uid, None)
            elif quote_body in text:
                containers.append(row.master_msg_id)
        if containers:
            combined = {member.master_msg_id for member in MsgLogMember.select(MsgLogMember.master_msg_id).where(
                MsgLogMember.master_msg_id.in_(containers)).distinct()}
            containers = [master_msg_id for master_msg_id in containers if master_msg_id in combined]
        if len(containers) > 5:
            return []
        for master_msg_id in containers:
            container = MsgLog.get_or_none(MsgLog.master_msg_id == master_msg_id)
            aggregate = container.aggregate if container is not None else None
            for child in (aggregate["children"] if aggregate else []):
                if quote_text_key(member_message(child).text or "") == quote_body:
                    identity = member_identity(child)
                    found[identity] = (*identity, child["author_uid"], child["author_name"])
        return list(found.values())

    @observe_database_method("get_previous_forum_message")
    def get_previous_forum_message(self, slave_chat_id: EFBChannelChatIDStr,
                                   current_chat_id: TelegramChatID) -> Optional[MsgLog]:
        """Find the latest canonical message from a previous Telegram supergroup."""
        return MsgLog.select().where(
            MsgLog.slave_origin_uid == slave_chat_id,
            MsgLog.master_msg_id.startswith("-100"),
            ~MsgLog.master_msg_id.startswith(f"{current_chat_id}."),
        ).order_by(MsgLog.time.desc(nulls="LAST"), MsgLog.master_msg_id.desc()).limit(1).first()

    @observe_database_method("get_recent_messages")
    def get_recent_messages(self, slave_chat_id: EFBChannelChatIDStr, limit: int = 1000,
                            after: Optional[Tuple[Optional[datetime.datetime], str]] = None) -> List[MsgLog]:
        """Get recent messages from a specific slave chat for migration purposes.

        Args:
            slave_chat_id: Slave chat identifier in string format
            limit: Maximum number of messages to retrieve (default: 1000). Use 0 for no limit.

        Returns:
            List[MsgLog]: List of recent message logs, ordered by time (oldest first)
        """
        base = MsgLog.select().where(MsgLog.slave_origin_uid == slave_chat_id)
        pages = []
        if after is None or after[0] is None:
            unknown = base.where(MsgLog.time.is_null(True)).order_by(MsgLog.master_msg_id)
            if after is not None:
                unknown = unknown.where(MsgLog.master_msg_id > after[1])
            pages.append(unknown)
        known = base.where(MsgLog.time.is_null(False)).order_by(MsgLog.time, MsgLog.master_msg_id)
        if after is not None and after[0] is not None:
            known = known.where(SQLTuple(MsgLog.time, MsgLog.master_msg_id) > after)
        pages.append(known)
        rows: List[MsgLog] = []
        for query in pages:
            if limit > 0:
                query = query.limit(limit - len(rows))
            rows.extend(query)
            if limit > 0 and len(rows) == limit:
                break
        return rows

    @staticmethod
    def _history_migration_target_filter(
        slave_chat_id: EFBChannelChatIDStr,
        target_chat_id: int,
        message_thread_id: Optional[TelegramTopicID] = None,
    ):
        thread_value = str(message_thread_id) if message_thread_id is not None else None
        base_filter = (
            (HistoryMigrationEntry.slave_chat_id == str(slave_chat_id)) &
            (HistoryMigrationEntry.target_chat_id == str(target_chat_id))
        )
        if thread_value is None:
            return base_filter & HistoryMigrationEntry.message_thread_id.is_null(True)
        return base_filter & (HistoryMigrationEntry.message_thread_id == thread_value)

    @observe_database_method("replace_history_migration_entries")
    def replace_history_migration_entries(
        self,
        slave_chat_id: EFBChannelChatIDStr,
        target_chat_id: int,
        message_thread_id: Optional[TelegramTopicID],
        entries: Iterable[Dict[str, object]],
    ) -> int:
        target_filter = self._history_migration_target_filter(
            slave_chat_id,
            target_chat_id,
            message_thread_id,
        )
        generation = uuid.uuid4().hex
        count = 0
        # Finish the finite read snapshot before taking any main-database write
        # lock. The temporary stream bounds RAM even for million-message chats.
        with tempfile.TemporaryFile() as spool:
            with database.atomic():
                if isinstance(database.obj, PostgresqlDatabase):
                    database.execute_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                for entry in entries:
                    pickle.dump(dict(entry, generation=generation), spool)
                    count += 1
            spool.seek(0)

            def prepared():
                for _ in range(count):
                    yield pickle.load(spool)

            for batch in chunked(prepared(), 32):
                with database.atomic():
                    HistoryMigrationEntry.insert_many(batch).execute()
            # Sorting the unpublished generation cannot change a replay already
            # in progress. Keep only a cursor page in RAM, then renumber in short
            # writer transactions after the ordering cursor has closed.
            spool.seek(0)
            spool.truncate()
            ordered = HistoryMigrationEntry.select(HistoryMigrationEntry.id).where(
                HistoryMigrationEntry.generation == generation,
            ).order_by(
                fn.COALESCE(HistoryMigrationEntry.source_time,
                            HistoryMigrationEntry.received_time).asc(nulls="FIRST"),
                HistoryMigrationEntry.received_time.asc(nulls="FIRST"),
                HistoryMigrationEntry.position, HistoryMigrationEntry.id,
            )
            with database.atomic():
                sql, params = ordered.sql()
                if isinstance(database.obj, PostgresqlDatabase):
                    # Peewee uses explicit BEGIN with driver autocommit enabled.
                    cursor = database.connection().cursor(name=f"history_sort_{generation}", withhold=True)
                    cursor.execute(sql, params)
                else:
                    cursor = database.execute_sql(sql, params)
                try:
                    while True:
                        identifiers = cursor.fetchmany(32)
                        if not identifiers:
                            break
                        for (identifier,) in identifiers:
                            pickle.dump(identifier, spool)
                finally:
                    cursor.close()
            spool.seek(0)
            positions = ((pickle.load(spool), position) for position in range(count))
            for batch in chunked(positions, 32):
                with database.atomic():
                    HistoryMigrationEntry.update(position=Case(HistoryMigrationEntry.id, batch)).where(
                        HistoryMigrationEntry.id.in_([identifier for identifier, _ in batch]),
                    ).execute()
            # Publishing one pointer makes the entire replacement visible.
            with database.atomic():
                HistoryMigrationTarget.insert(
                    slave_chat_id=str(slave_chat_id), target_chat_id=str(target_chat_id),
                    message_thread_id=str(message_thread_id) if message_thread_id is not None else "",
                    generation=generation,
                ).on_conflict(
                    conflict_target=[HistoryMigrationTarget.slave_chat_id,
                                     HistoryMigrationTarget.target_chat_id,
                                     HistoryMigrationTarget.message_thread_id],
                    update={HistoryMigrationTarget.generation: generation},
                ).execute()
        obsolete = target_filter & (
            HistoryMigrationEntry.generation.is_null(True) | (HistoryMigrationEntry.generation != generation)
        )
        after_id = 0
        while True:
            ids = [row.id for row in HistoryMigrationEntry.select(HistoryMigrationEntry.id)
                   .where(obsolete & (HistoryMigrationEntry.id > after_id))
                   .order_by(HistoryMigrationEntry.id).limit(32)]
            if not ids:
                break
            HistoryMigrationEntry.delete().where(HistoryMigrationEntry.id.in_(ids)).execute()
            after_id = ids[-1]
        return count

    @staticmethod
    def _history_entry_target():
        return HistoryMigrationTarget.select(HistoryMigrationTarget.generation).where(
            (HistoryMigrationTarget.slave_chat_id == HistoryMigrationEntry.slave_chat_id) &
            (HistoryMigrationTarget.target_chat_id == HistoryMigrationEntry.target_chat_id) &
            (HistoryMigrationTarget.message_thread_id == fn.COALESCE(HistoryMigrationEntry.message_thread_id, ""))
        )

    def _reclaim_inactive_history_at_startup(self):
        # The data-directory lock is held and this manager has not been exposed
        # to preparation workers yet. Never run this sweep during preparation.
        after_id = 0
        while True:
            rows = list(HistoryMigrationEntry.select(
                HistoryMigrationEntry.id, HistoryMigrationEntry.generation,
                self._history_entry_target().alias("published_generation"),
            ).where(HistoryMigrationEntry.id > after_id).order_by(HistoryMigrationEntry.id).limit(256).dicts())
            if not rows:
                return
            # A legacy entry (no generation) without a target compares equal: it is published.
            obsolete = [row["id"] for row in rows if row["generation"] != row["published_generation"]]
            if obsolete:
                HistoryMigrationEntry.delete().where(HistoryMigrationEntry.id.in_(obsolete)).execute()
            after_id = rows[-1]["id"]

    @observe_database_method("has_pending_history_migrations")
    def has_pending_history_migrations(self) -> bool:
        return self.get_next_history_migration_target() is not None

    @observe_database_method("get_next_history_migration_target")
    def get_next_history_migration_target(
        self, target_chat_id: Optional[int] = None,
        message_thread_id: Optional[TelegramTopicID] = None,
    ) -> Optional[HistoryMigrationEntry]:
        # Seek one head per published generation; ordering a combined
        # visibility predicate can instead scan every unpublished staging row.
        # A topic scopes the search to one replay lane: topics of a chat are
        # ordered only within themselves, so one topic must not hide the others.
        thread_value = str(message_thread_id) if message_thread_id is not None else None
        published_filter: list[object] = []
        if target_chat_id is not None:
            published_filter.append(HistoryMigrationTarget.target_chat_id == str(target_chat_id))
        if thread_value is not None:
            published_filter.append(HistoryMigrationTarget.message_thread_id == thread_value)
        head = HistoryMigrationEntry.select(HistoryMigrationEntry.id).where(
            HistoryMigrationEntry.generation == HistoryMigrationTarget.generation,
        ).order_by(HistoryMigrationEntry.position, HistoryMigrationEntry.id).limit(1)
        published_id = HistoryMigrationTarget.select(
            fn.MIN(EnclosedNodeList([head]))
        ).where(*(published_filter or (True,))).scalar()
        legacy_filter = HistoryMigrationEntry.generation.is_null(True) & ~fn.EXISTS(self._history_entry_target())
        if target_chat_id is not None:
            legacy_filter &= HistoryMigrationEntry.target_chat_id == str(target_chat_id)
        if thread_value is not None:
            legacy_filter &= HistoryMigrationEntry.message_thread_id == thread_value
        legacy_id = HistoryMigrationEntry.select(HistoryMigrationEntry.id).where(
            legacy_filter
        ).order_by(HistoryMigrationEntry.position, HistoryMigrationEntry.id).limit(1).scalar()
        ids = [identifier for identifier in (published_id, legacy_id) if identifier is not None]
        return HistoryMigrationEntry.get_by_id(min(ids)) if ids else None

    @observe_database_method("get_pending_history_migration_targets")
    def get_pending_history_migration_targets(self) -> List[Tuple[int, Optional[int]]]:
        """Return every (target chat, topic) pair that still has unpublished entries.

        Replay is serialized per topic, not per chat, so this is the set that
        deserves its own replay lane.
        """
        published = HistoryMigrationTarget.select(
            HistoryMigrationTarget.target_chat_id, HistoryMigrationTarget.message_thread_id,
        )
        legacy = HistoryMigrationEntry.select(
            HistoryMigrationEntry.target_chat_id, HistoryMigrationEntry.message_thread_id,
        ).where(
            HistoryMigrationEntry.generation.is_null(True) & ~fn.EXISTS(self._history_entry_target())
        )
        pairs = {
            (int(row.target_chat_id), int(row.message_thread_id) if row.message_thread_id else None)
            for row in list(published) + list(legacy)
        }
        return [
            pair for pair in sorted(pairs, key=lambda pair: (pair[0], -1 if pair[1] is None else pair[1]))
            if self.get_next_history_migration_target(*pair) is not None
        ]

    @observe_database_method("get_pending_history_migration_target_ids")
    def get_pending_history_migration_target_ids(self) -> List[int]:
        published = HistoryMigrationTarget.select(HistoryMigrationTarget.target_chat_id)
        legacy = HistoryMigrationEntry.select(HistoryMigrationEntry.target_chat_id).where(
            HistoryMigrationEntry.generation.is_null(True) & ~fn.EXISTS(self._history_entry_target())
        )
        target_ids = {int(row.target_chat_id) for row in published}
        target_ids.update(int(row.target_chat_id) for row in legacy)
        return [target_id for target_id in sorted(target_ids)
                if self.get_next_history_migration_target(target_id) is not None]

    @observe_database_method("get_history_migration_entries")
    def get_history_migration_entries(
        self,
        slave_chat_id: EFBChannelChatIDStr,
        target_chat_id: int,
        message_thread_id: Optional[TelegramTopicID] = None,
        limit: Optional[int] = None,
        after: Optional[Tuple[int, int]] = None,
    ) -> List[HistoryMigrationEntry]:
        target_filter = self._history_migration_target_filter(
            slave_chat_id,
            target_chat_id,
            message_thread_id,
        )
        generation = HistoryMigrationTarget.select(HistoryMigrationTarget.generation).where(
            (HistoryMigrationTarget.slave_chat_id == str(slave_chat_id)) &
            (HistoryMigrationTarget.target_chat_id == str(target_chat_id)) &
            (HistoryMigrationTarget.message_thread_id == (str(message_thread_id) if message_thread_id is not None else ""))
        ).scalar()
        generation_filter = (
            (HistoryMigrationEntry.generation == generation) if generation is not None
            else HistoryMigrationEntry.generation.is_null(True)
        )
        query = (
            HistoryMigrationEntry.select()
            .where(target_filter & generation_filter)
            .order_by(HistoryMigrationEntry.position.asc(), HistoryMigrationEntry.id.asc())
        )
        if after is not None:
            position, identifier = after
            query = query.where(
                SQLTuple(HistoryMigrationEntry.position, HistoryMigrationEntry.id) > (position, identifier)
            )
        if limit is not None:
            query = query.limit(limit)
        return list(query)

    def get_history_migration_ownership_keys(self, entry_ids: Collection[int]) -> List[str]:
        keys = {}
        with connection_scope(self._managed_database):
            for batch in chunked(entry_ids, 100):
                for entry in HistoryMigrationEntry.select(
                    HistoryMigrationEntry.id, HistoryMigrationEntry.generation,
                ).where(HistoryMigrationEntry.id.in_(batch)):
                    keys[entry.id] = entry.ownership_key
        return [keys[identifier] for identifier in entry_ids]

    def existing_history_ownership(self, keys: Collection[str]) -> set[str]:
        ids = [int(key.rsplit(":", 1)[1]) for key in keys]
        with connection_scope(self._managed_database):
            return {entry.ownership_key for entry in HistoryMigrationEntry.select(
                HistoryMigrationEntry.id, HistoryMigrationEntry.generation,
            ).where(HistoryMigrationEntry.id.in_(ids))} & set(keys)

    @observe_database_method("delete_history_migration_entry")
    def delete_history_migration_entry(self, entry_id: int) -> int:
        return int(
            HistoryMigrationEntry.delete()
            .where(HistoryMigrationEntry.id == entry_id)
            .execute()
        )
