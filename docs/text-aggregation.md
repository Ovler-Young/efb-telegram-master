# Text aggregation

Text aggregation puts texts that follow each other into one Telegram message, a
*combined message* (also called a *container*). Each source message in it is a
*member*: ETM keeps its full text, author, reply excerpt and time, so it can
still be edited or removed on its own.

## Edits and removals

| The source message | What the combined message shows |
|---|---|
| is live | Author, time and text. |
| was removed | The text struck through, or `[message removed]` if it had no text. One that an older version of ETM marked as removed keeps that marker, `[message removed]` or `[removed]`. |
| became a message of its own, because it no longer fits or because it got media or commands | `[message moved]`, or `[moved]` when the combined message is long. |

An edit that comes after a removal shows the message again, with the edited text.

When a slave channel sets `msg.vendor_specific["blueset.telegram.source_time"]`
to the Unix time a message was first sent, the chat shows that date and time
(`2026-12-16 17:37:51`) instead of the arrival time, also in the header of media
and on a button of its own under a sticker, while `msglog.time` stays the
delivery time. Telegram delivers such a message without a sound.

## Per-chat preference

Each source chat has a text aggregation preference with three values, stored in
`slavechatinfo.text_aggregation_enabled` (a nullable boolean) and read at
startup:

| Stored value | Meaning |
|---|---|
| `NULL` | Inherit: follow the configured rules. |
| `True` | Aggregation is on for this chat, regardless of rules. |
| `False` | Aggregation is off for this chat, regardless of rules. |

Whether a new text message is aggregated is decided in this order:

1. The global `text_aggregation` flag. If it is off, nothing is aggregated, whatever the chat preference says.
2. The chat's stored value, when it is `True` or `False`.
3. Otherwise `text_aggregation_rules` when configured; else `text_aggregation_origins` and `text_aggregation_chat_types` (a missing filter allows everything).

Messages with commands are never aggregated. This decision is about texts:
[messages in parts](#messages-in-parts) and [pictures in a
row](#pictures-in-a-row) share a Telegram message by rules of their own. Texts
right after a photo join the photo's caption (up to 1024 characters) under the
same conditions as other texts. After a restart, or for a picture sent as a file
(one that is long and thin, or that cannot be made small enough for a photo),
they start a new message. An image or GIF without text whose bytes equal the image just sent
in the same run is not sent again: it joins as a `(+1)` line under its sender's
header. Edits of a source that is already a member are not subject to this
decision.

### The `/aggregation` command

Bot admins use `/aggregation` in a group or topic linked to a source chat:

| Command | Effect |
|---|---|
| `/aggregation` | Show the current state and where it comes from (`inherited`, `chat override: on`, `chat override: off`). |
| `/aggregation on` | Store `True`. |
| `/aggregation off` | Store `False`. |
| `/aggregation reset` | Store `NULL` (inherit again). |

Any other argument gets the usage text. When a group links several source
chats, the command asks which chat to change. If the global switch is off, the
reply says so, because it overrides the preference.

## Updates that ETM holds or retries

An edit or removal that cannot be built is held in the outbound queue as
`aggregation_failed:IllegalAggregationTransitionError`, and the other rows go
on. This happens, for example, if its target message never came into being, or
if the edit no longer fits its combined message. The log has no line for it.

`python3 -m efb_telegram_master.queue_report --data-dir <channel data directory>`
counts the held rows of each chat and topic under `blocked rows`. Add
`--lane CHAT:TOPIC` to list the rows of one topic with their ids, the first 25
unless `--limit N` asks for more, and `--row ROW_ID` for the details of one row.
Report a held row with the log lines around it. When the queue is in PostgreSQL,
add `--dsn "host=... dbname=... user=..."` (the password comes from `PGPASSWORD`
or `~/.pgpass`, never the command line). An install whose `database.options` sets
`search_path` puts the same schema in the DSN
(`options=-csearch_path=<schema>`). With `--dsn`, `--data-dir` is used only to
size `outbound-media/`, and the script needs only `psycopg2`. Without `--dsn`
it refuses a data directory whose queue moved to PostgreSQL, because the
retained SQLite copy shows stale rows.

The [delivery recovery guide](delivery-recovery.md#queue-row-states) lists the
other states of a queue row and what to do about them.

Two log lines mean that Telegram has a message, but ETM could not write it to
its message log:

* `Receipt of queue row 12 (aggregation kind 'logical') cannot be reconciled; it stays queued and is retried: ...`,
  logged once per row.
* `MsgLog reconciliation failed for durable queue row 12: ...`, for example with
  `A stale receipt cannot redirect a newer source version.`

ETM retries the write with growing waits and does not send the message again.
Other rows continue. Report such a line with the log lines around it.

### Kinds of queue rows

`queue_report --row` and some log lines name the kind of a row:

| Kind | What the row does |
|---|---|
| `logical` | Sends new messages, alone or as an addition to a combined message. More can still join them. |
| `member_update` | Edits or removes messages in a combined message, or marks one as moved. |
| `aggregate` | Sends or edits a combined message; ETM has started to send it. |
| `source` | Sends, edits or removes a message that is not in a combined message. |
| `redirect` | Sends a message that left its combined message. |
| `boundary` | Sends media, a message with commands or a full-content attachment between texts. |

## Reasons for a new combined message

ETM ends a combined message, so that the next text starts a new one, for one of
these reasons:

| Reason | Cause |
|---|---|
| `telegram-destination` | A new Telegram message arrived in the chat or topic. |
| `route-changed` | The source now delivers to another chat or topic. |
| `idle` | No new message for `text_aggregation_idle_seconds`. |
| `capacity` | The messages that still wait in the queue fill a combined message: one more would exceed `text_aggregation_max_members` or `text_aggregation_max_payload_bytes`, or Telegram's limit on its length or files. |
| `independent-delivery` | A media, command or oversized message is sent on its own. A [low-priority](delivery-recovery.md#low-priority) one, such as a QQ sticker, does not count here (see below). |
| `split-tail-<kind>` | A batch that was not sent yet was split, and its last row is now a `boundary`, `source` or `redirect` row. |

At most once a minute the log has a WARNING with a tally of them, for example
`Live aggregation container closes in the last interval: {'idle': 3, 'capacity': 1} (latest capacity)`.

A new combined message also starts in these cases, which the tally does not count:

* The last one is full and already in the chat, or on its way.
* A low-priority message, a QQ sticker or a large file, stands below the last one.
  Until it is in the chat, which can take a while, texts still join the message above it.
* The bot that sent the last one cannot send now, because of a rate limit for
  example. Only that bot can add to its message, so another bot starts a new one
  and the texts do not wait. As long as the first bot can send, it goes on.

## Messages in parts

A slave channel may have to hand over one source message as several EFB
messages, for example a QQ message with text and pictures. It marks each of
them with `msg.vendor_specific["blueset.telegram.message_part"]`, such as
`{"id": "123", "number": 1, "total": 5}`. The first part has the `uid` of the
source message, the others add `_1`, `_2` and so on. ETM collects the parts and
sends them as one Telegram message with every picture, GIF and video in its
place. This does not depend on the text aggregation preference of the chat. Each
part is a member under one shared header.

- A message with a single file goes out as a normal photo, GIF or video with the
  text as its caption. If the text is longer than a caption, it is a message of
  its own.
- With `"rich": True` in the mark of at least one part, a message with a single
  file goes out like one with several, with the file in its text, also if the
  text is longer than a caption. Telegram can add files to such a message later,
  but not to a photo.
- Parts that exceed Telegram's limits (see [below](#how-long-a-message-with-files-can-be))
  go out as several messages in order. The cut is between two senders of a
  forwarded record where possible. When a source message with several files is
  cut for its length, each piece keeps its files in its text, also a piece with
  a single one. A single part that is too long for any such message is sent on
  its own, shortened, with the whole text attached as a file.
- The same happens to parts with more GIFs than `ANIMATION_LIMIT` in
  `aggregate.py`. A bot can send about 10 GIFs in five minutes, and Telegram
  refuses a message with more of them every time. A message that is already in
  the queue is cut when it is sent. A delivered message with more GIFs keeps
  them, and still takes edits and removals.
- Any other part, such as a sticker or a file, is a message of its own between
  the parts before and after it.
- If the last part has not come 60 seconds after the first one, the parts that
  came are sent without it.
- Removing the first part removes all of them. An edit changes only the part it
  names. A photo with a caption cannot take a second picture, so that picture
  goes out on its own and its part shows `[message moved]`.
- A reply in Telegram goes to the first part, without a menu, if everything in
  the message is from one sender.

### How long a message with files can be

Telegram has two limits for a text with files in it:

| Limit | What happens above it |
|---|---|
| 32,768 characters of visible text. Tags and link addresses do not count, a line break counts as one. | Telegram refuses the message. |
| 34,996 bytes of HTML in UTF-8, with every tag, link address and custom emoji, and `<br/>` for each line break. | The Bot API server cuts the HTML there without an error. Files after the cut are lost, and ETM holds the message as delivery unconfirmed. |

ETM keeps every such message under both: a message that is full takes no more
parts, texts or pictures, and an edit that no longer fits makes its member a
message of its own. A Chinese character takes 3 bytes, so Chinese text reaches
the second limit at about 11,000 characters.

A message can also have 50 files. The limits of a text without files (4096
characters) and of a caption (1024) count characters.

## Pictures in a row

A slave channel may set `msg.vendor_specific["blueset.telegram.sent_time"]` to
the Unix time, in whole seconds, at which a message was sent in its app.
Pictures, GIFs and messages in parts that one sender posts at most 15 seconds
apart by this time then share one Telegram message. This does not depend on the
text aggregation preference of the chat. A picture without `sent_time` is sent
as before.

- The first picture goes out at once as a normal photo. Telegram cannot add a
  picture to a photo, so when the next one comes, ETM sends a new message with
  both, without a notification, and then deletes the photo. Later pictures join
  the new message by an edit; those that come while an edit is on its way share
  the next one.
- The photo stays, and the pictures after it share a message, if the photo was
  edited, recalled, reacted to in the slave app or replied to in Telegram, if it
  is more than 60 seconds old, or if another bot sends the new message. The
  photo also stays if one of these happens while the new message is on its way,
  or if Telegram leaves its picture out of the new message; the picture is then
  in both, and later changes are shown in the new one.
- Replies to the photo, and recalls and edits of its source, go to the new
  message.
- The deletion is queued in the same step that hands over the new message, so a
  restart does not skip it. If Telegram refuses the deletion, the photo stays
  and ETM does not try again.
- A message of another sender, a file, a new Telegram message in the
  chat or a restart of ETM ends the run. A sticker or a file of 100 MB or more ends it
  once it is in the chat, as for texts. A message that is full (50 files or
  [too long](#how-long-a-message-with-files-can-be)) does not: the next picture
  starts another message.
- One call uploads at most `ANIMATION_LIMIT` GIFs. If more of them wait, the
  others join the message by the next edit. GIFs that Telegram already has do
  not count, so a run can have any number of them up to the 50 files.
- A text of the same sender joins the run if text aggregation applies to the
  chat, and ends it otherwise.
- Pictures that wait in the queue are ordered by `sent_time`. One that comes
  late is added at the end of a message that is already in the chat.

## Author custom emoji

An author header in a combined message shows the author's custom emoji (the
`user_emoji` section of the README) when the emoji was ready as the source
arrived; otherwise it shows the plain header, and the emoji is created in the
background for that author's later messages. A source already in a container
keeps the header it arrived with when the container is edited later. The
container is rendered from memory when it is sent or edited, without waiting
for an avatar download or emoji creation, and a sender bot that may not send
custom emoji gets plain headers.
