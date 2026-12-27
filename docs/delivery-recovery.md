# Recovering an unconfirmed send without sending it again

A timeout or disconnected HTTP response is not proof that Telegram rejected a
message. The remote side may have accepted it. Message-creating queue operations
and text/caption edits persist `delivery_hold='in_flight'` before executor
submission. The hold is cleared only for a definite rejection/pre-send connection
failure, or by saving an actual completion receipt. An attempt a restart
interrupted is settled when the queue opens (see below). An ambiguous failure of
a send is stored as `uncertain:<exception-class>/<cause-class>`. Whenever a row
is held after a Telegram error (uncertain or rejected), the error's text is kept
next to the hold in `hold_reason`, cut to 200 characters: Telegram's description
for a rejection, such as `Chat not found`, or the transport's, such as
`Timed out`. Other exceptions leave it empty. For a send that uploads a file it
says how far the upload is (see [After a restart](#after-a-restart)). No message
contents, request objects, tokens or exception tracebacks are stored in either column.

Held rows keep their payload, sidecar and original MsgLog context. They are not
silently marked sent and are not deleted. Other runnable rows, including newer
messages to the same chat, continue. Definite RetryAfter rejections still retry
at the requested deadline. ConnectError/ConnectTimeout/PoolTimeout causes are
also retryable because the HTTP request was not sent. After a read/write failure
or another unknown network outcome, a queued message-creating call is sent once
more after the transport retry delay; its sender rests in that chat for a minute,
so another sender that is in the chat takes it (a [low-priority](#low-priority) row
rests instead of its sender). Most such sends never reached the
chat, so a duplicate is rare. The earlier try is recorded in `unconfirmed_at`, and
a second unknown outcome holds the row as above. The log shows `Telegram did not
confirm the send ... sending it once more`. A call whose caller waits for the
answer (creating a forum topic, for example) is held at once.

A flood wait (`RetryAfter`) counts for the bot that got it, and another bot in the
chat may take the refused row at once. Telegram limits how many GIFs a bot uploads,
over all chats together; GIFs sent by their file ID do not count. So a wait on a call
that uploads a GIF, alone or in a message or edit, stops the GIFs of that bot in
every chat, while its texts, pictures and stickers go on. Any other wait stops
everything the bot sends to that chat. If every bot has to wait, the row goes out
by the first one whose wait ends, and only the later rows of its topic stay behind
it. That a text has GIFs in it is known only once the row was tried; from then on
it is not offered to a bot that waits for GIFs. After a wait of 8 seconds or less
on a GIF, which means that Telegram failed to take it, the bot is also the last
choice for GIFs in every chat for ten minutes. Waits are not stored: after a
restart each bot is asked once more, which does not lengthen its wait.

A blocking call (its caller waits for the answer) fails at once on a flood wait.
Only a call that replaces the media of a message waits in the queue like other
rows, if the wait ends before its caller gives up. If ETM stops during the wait,
the caller gets an error, and the edit is sent after the restart.

A text or caption edit (`edit_message_text`, `edit_message_caption`) whose
result is ambiguous for the same reasons is not held, unless it appends new
messages to an aggregated container: that edit is their only copy, so it is held
like a send. Repeating any other edit over the same text is harmless, while
replaying an old edit over newer text is not. So the edit is released and tried
once more after the transport retry delay, still ahead of the later rows of its
chat and topic. If Telegram answers that try with "message is not modified", the
earlier try was applied: a text edit is completed as delivered and its MsgLog
update is written. A caption edit is held as
`uncertain:InvalidTelegramResponseError/BadRequest` instead, because only
Telegram's answer would tell MsgLog the message's media. The edit is dropped, and
its MsgLog update with it, when a later queued row edits the same message with its
complete text (an edit made in the bot or a source-side edit of a standalone
message), or when Telegram did not confirm an earlier try of it either. That
earlier try is recorded in `unconfirmed_at`, so a second ambiguous result drops
the edit after a restart too. A try refused before it reached Telegram (a
connection failure) is retried as usual and does not count. A later update of an
aggregated container does not count as a newer edit. It is built from the
confirmed container and does not carry this edit's content, so the older edit
gets its second try first. The log shows `Telegram did not confirm the edit ...
trying it once more` or `... dropped because ...`. A blocking caller of a dropped
edit gets the transport error. An edit interrupted by a restart is
sent again when the queue opens (see below).

An edit with pictures or files in its text may be the only copy of them, so an
ambiguous result never drops it, not even for a newer edit: after a second one it
is held like a send. If its second try answers "message is not modified", Telegram
gets the same content once more with an invisible character in front, because only
an accepted edit returns the file IDs. If Telegram refuses a message with files in
its text, nothing is posted. The files it refuses are then found and left out; the
log shows `file 2 of 3 discarded: error=...`. A refused GIF or video is sent as a
document first (`goes out as a document`). A flood wait does not start that
search again. A temporary file that is gone when the message is sent is left out and
logged in the same way; a message without text is dropped when all its files are gone.
If no single file is the cause, for example with more than 32,768 characters of text,
the send or edit is held with its files as `supplement_failed:BadRequest`
(`aggregation_failed:BadRequest` when later rows are ordered behind it). An edit that
would change nothing is not held for its files.

Telegram now and then refuses a good picture with `Image_process_failed` and takes it
minutes later. So a queued send or edit with a picture refused for this reason, alone
or in a message, is tried again 5 seconds, 1 minute and 4 minutes after the first try;
the log shows `Telegram refused a picture ... trying it again`. The later rows of its
chat and topic wait for it, other topics and the bot do not. Only a picture that is
still refused then is left out, or its row held or discarded if it is alone. The tries
are counted in memory, so a restart begins them anew. A call whose caller waits for
the answer is not tried again, except for a picture that is filled in late.

This is not an exactly-once transport guarantee: after loss of the response,
remote success requires evidence. No increasing retry count, arbitrary file-size
limit, or longer timeout can supply that missing evidence.

## An already repeating file from an older version

1. Stop EFB and its automatic restarts. Keep the queue, media files and MsgLog.
2. Identify the **queue row ID** from the matching EFB failure log. A repeated
   filename alone does not distinguish one retrying row from several source rows.
3. Install this revision while EFB is stopped. Inspect the row using:

   ```sh
   python -m efb_telegram_master.hold_send --data-dir /channel/data --row-id ROW_ID
   ```

   After checking the reported operation and chat, add `--apply`. This records
   an operator hold before restarting, so the old queued row is not sent once
   more on startup. It changes only queue metadata, never media or MsgLog. The
   helper refuses to run while the data-directory lock is held by EFB.

   When the queue is in PostgreSQL, add `--config` with the private YAML file that
   holds the same `database` settings the bot uses (only its `database` mapping is read):

   ```sh
   python -m efb_telegram_master.hold_send --data-dir /channel/data --row-id ROW_ID \
     --config /private/path/postgresql.yaml
   ```

   It then holds the row in PostgreSQL and also refuses while a running ETM owns the
   queue, even one started from another data directory or host. After the queue moved
   into PostgreSQL, running it without `--config` is refused, because the retained
   `outbound-queue.sqlite3` is a frozen copy that no longer sends.
4. Start EFB. As a configured EFB administrator, **reply to the original, already
   delivered bot message** with `/confirm_send ROW_ID`. A forward is not accepted.
   The chat and sending bot must match the recorded attempt. An operator hold
   from an old version accepts only one of the currently configured bots.
5. The reply supplies the actual Telegram Message and file ID. The handler keeps
   the actual author separate from the bot that issued the observed file ID.
   It saves both in the receipt and invokes MsgLog reconciliation without
   resending the confirmed message. The queue row/media are removed only after
   successful MsgLog reconciliation. On a database failure the receipt stays
   `sent_pending` and is retried as a log write, never as another upload.

The command deliberately does not delete any duplicate messages already on
Telegram and does not fabricate a message ID. Confirming the wrong queued item
would create a wrong mapping; choose the actual row and its actual delivered
message. If no delivered message can be established, keep the row held and
investigate. There is no automatic "assume failure and resend" timer.

Do not downgrade to a revision that ignores `delivery_hold`: it can replay held
rows. The current decoder accepts older author-only receipts and new receipts
with a separate file-ID issuer; older code cannot decode the new three-element
receipts, even though their format prefix is unchanged. This is not rollback
compatibility. The migration backup includes the queue columns and receipts.
Historically misrecorded file owners are not retroactively repaired.

## Primary messages and supplemental work

For long text or captions, the primary response receipt and a separate durable
full-content attachment request commit together. MsgLog reconciles the primary
message independently of the attachment. A failed attachment does not cause the
primary message to be resent. Permanent supplemental rejection retains the work
with a `supplement_failed:` hold. A supplemental send whose answer is lost is sent
once more like any other send; if that answer is lost too, the row is held as
uncertain and needs confirmation of its own. Confirming a held primary message
also preserves any required supplemental work.

History media acquisition has a different retry boundary: after an explicit copy
rejection, a transient `get_file` or download failure can retry before any
fallback upload is attempted. Acquisition backoff persists across restart,
caps its exponential component at 60 seconds and respects a longer RetryAfter.
Permanent acquisition rejection or an unavailable issuer retains failed work.
A copy or upload whose answer is lost is sent once more, and held as uncertain if
that answer is lost too.

## Diagnostics

`etm_outbound_failures_total{stage="uncertain"}` counts newly detected ambiguous
results of sends. A send tried once more counts as a retry with reason
`unconfirmed_send`, a retried edit as one with reason `unconfirmed_edit`,
and a dropped edit as a `terminal` failure. A healthy worker can coexist with held
records; queue depth alone does not mean that those records are awaiting a safe
automatic retry.

This query lists the held rows:

```sql
SELECT id, operation, telegram_chat_id, delivery_state, delivery_hold, hold_reason,
       attempt_sender_bot_id, attempt_started_at,
       completion_receipt IS NOT NULL AS has_receipt
FROM outbound_queue
WHERE delivery_hold IS NOT NULL;
```

`python -m efb_telegram_master.queue_report --data-dir /channel/data` reports on the
whole queue. The [text aggregation guide](text-aggregation.md#updates-that-etm-holds-or-retries)
has its options for PostgreSQL.

* `blocked rows` counts the rows of each chat and topic that are held or `sent_pending`.
* `held rows: error text` groups the held rows that have an error text by hold and
  text. `--row ROW_ID` prints the `hold_reason` of one row.
* `dispatchable` counts the rows that are ready to be sent.
* `head per destination` shows the next row of each chat and topic, without
  [low-priority](#low-priority) rows. For a deferred row, `retry_in_s` is the time until
  its next try. The row shown may still wait for an earlier row that keeps failing.
* `--lane CHAT:TOPIC` lists the rows of one topic, the first 25 unless `--limit N` asks
  for more. `sendable` means that a row is ready, `behind predecessor` that it waits
  for an earlier one.

Startup sweeps unreferenced media sidecars only for a queue of at most 2000
rows, because the sweep reads the payload of every queued row. A larger queue
logs `Skipping the outbound media sweep` and keeps every sidecar; the sweep
resumes as the queue drains. Delivery never depends on it.

Undecodable queued payloads remain held as `invalid_payload`, preserving the row
and existing media while allowing later runnable rows to continue. This hold
indicates a payload problem, not evidence that Telegram accepted the message.

### Log lines of the outbound worker

One worker thread delivers the queue. Each running call to Telegram takes a worker
slot; the flag `send_worker_count` sets how many there are, 8 by default and 64 at
most. None of these lines means that a row was dropped:

| Log line | Meaning |
|---|---|
| `Outbound recovery stopped; durable rows retained: ...` | The queue hit a database error. The worker stops, and ETM then stops itself. The service manager must start it again (`Restart=always`, with a `RestartSec`). |
| `Outbound scheduler left N dispatchable head(s) undispatched ... while queued rows remain` | Rows are waiting, but none has a retry time and no call is running. ETM looks again 30 seconds later. The line comes at most once a minute. If N is 0, every waiting row is behind an earlier one. |
| `Queued rows were deferred by predecessor links that never resolve; ...` | The waiting rows all wait for each other. ETM sends the oldest row of each chat and topic anyway. |
| `Outbound worker permits were held without a submitted call; resetting them. Queued rows are retained.` | All worker slots were taken although no call was running. ETM frees them and goes on. |
| `Choosing a sender for queue row N failed; the row stays queued and is retried in 30 seconds.` | A traceback follows. Other rows go on. |
| `Outbound worker slot release for queue row N has no matching reservation; ignored.` | The row had no worker slot to free. Nothing was changed. The line can also say `slot own`. |

### SQLite version

SQLite 3.7.0 to 3.51.2 has a rare bug that can corrupt a database in WAL mode, which
ETM uses for its message database and its queue. The bug is fixed in 3.51.3 and later,
and in 3.44.6 and 3.50.7: see [SQLite's page on WAL](https://sqlite.org/wal.html). Run
ETM with a fixed version. The version that counts is the one of its Python,
`python -c "import sqlite3; print(sqlite3.sqlite_version)"`, not that of the `sqlite3`
command. ETM does not replace the host's SQLite library.

## Queue row states

Every row of the outbound queue (the `outbound_queue` table, in `outbound-queue.sqlite3`
on SQLite and in the same PostgreSQL schema as the message tables on PostgreSQL) is in
exactly one state, read from its `delivery_state` and `delivery_hold` columns (and `reconcile_after` for a
deferred row). `hold_reason` only explains a hold with the error's text or says how far an upload is, and
`unconfirmed_at` only marks a send or edit whose earlier try Telegram did not confirm;
neither decides a state. A queue written by an earlier version gains both
columns when this version opens it (SQLite) or at database startup
(PostgreSQL); rows from before then have them empty. An earlier version still
runs on the upgraded queue and ignores the columns, but its `migrate_db` refuses to move an upgraded
SQLite queue (`Unsupported columns`), so move a queue with the version that last
ran the bot. Verify or finish a move with the version that started it: this
version cannot verify a move made by a version without these columns. The table's rule for `priority`
also changes once, see [Low priority](#low-priority). On a queued row `reconcile_attempts` counts its failed attempts
in a row; from 3 on it no longer holds back the rows after it (see
[Order within a topic](#order-within-a-topic)).

| State | `delivery_state` / `delivery_hold` | Meaning | Operator action |
|---|---|---|---|
| waiting | `queued` / NULL | Will be sent when its destination's turn comes. | None. |
| deferred | `queued` / NULL, `reconcile_after` ahead | Media acquisition failed before any send, or a send kept failing with a retryable error (a connection that never reached Telegram, a chat migration) for 3 attempts; retried after a backoff. Earlier failed sends are retried after a backoff the scheduler keeps in memory, and the row stays waiting. | None. |
| in_flight | `queued` / `in_flight` | Attempt recorded before submission. Only a send in progress is in this state: opening the queue settles any row a restart left here: a send or an edit back to waiting, or a send already tried once, or whose upload was complete, into `uncertain:TimedOut/Restart`. | None while the bot runs. |
| uncertain | `queued` / `uncertain:<Class>[/<Cause>]` | Ambiguous result of a send that was already tried once more, or that its caller waited for: Telegram may have accepted it. `uncertain:TimedOut/Restart` is such a send a restart interrupted, or one it interrupted after the upload of its file was complete. An edit is retried once or dropped instead, unless it appends new messages (see the top of this guide). | `/confirm_send` on the delivered message. |
| uncertain (operator) | `queued` / `uncertain:operator_observed_delivery` | Held offline by `hold_send` for a send already seen on Telegram. | `/confirm_send`; any configured bot is accepted. |
| invalid_payload | `queued` / `invalid_payload` | The stored request cannot be decoded, or has a payload version that is no longer read; `hold_reason` says which. Not evidence of delivery. | Investigate the row. |
| history_failed | `queued` / `history_failed:<Class>` | History replay was rejected. | Investigate, or `/confirm_send` if it was delivered. |
| supplement_failed | `queued` / `supplement_failed:<Class>` | The full-content attachment of a long message was rejected; the primary message is unaffected. Or a whole message with files in its text was rejected, and nothing was posted. | Investigate the row. |
| aggregation_failed | `queued` / `aggregation_failed:<Class>` | An aggregated text batch, or a row others are ordered behind, failed for good. A batch that was never sent as one Telegram message cannot be confirmed with `/confirm_send`. A queued edit or removal that cannot be built from its own stored state (for example, its target message never came into being) is held as `aggregation_failed:IllegalAggregationTransitionError`. | Investigate the row. |
| unrecognized hold | `queued` / any other text | A hold written by another version. Kept and never sent. | Use the version that wrote it, or `/confirm_send`. |
| sent_pending | `sent_pending` / NULL | Telegram receipt saved; the MsgLog write is retried with backoff. | None. |
| absent | no row | Not yet enqueued, or removed. | None. |

While the bot runs, only `/confirm_send` ends a hold. The bot never removes a
held row or its media by itself. A held row that can never be sent is cleared
offline. It is removed;
or, for a row found not delivered, its caption is sent as text when its media
file is gone, or the row is sent again when it was held after a timeout and its
files are still there:

```sh
python -m efb_telegram_master.clear_unsendable --data-dir /channel/data
python -m efb_telegram_master.clear_unsendable --data-dir /channel/data \
    --not-delivered not-delivered.txt --apply
```

Without `--apply` it only prints counts. With a PostgreSQL queue, add `--config`
with the bot's `database` settings, as for `hold_send`. It refuses while a bot
owns the queue (the data directory's lock files, or the PostgreSQL queue's
session lock), so stop EFB first. It never sends anything itself and decides
from the rows and files present when it runs. These rows are removed:

| Reason | Row |
|---|---|
| `missing_media` | Held; an external media file it names (a local path or `file://` URI, such as a file staged for a local Bot API server) is gone. Web URLs are fetched again on replay and do not count. A listed row with a caption may send its caption instead (below). |
| `missing_sidecar` | Held; a queue-owned file it names in `outbound-media/` is gone. A listed row with a caption may send its caption instead (below). |
| `invalid_payload` | Held as `invalid_payload`. |
| `rejected_batch` | Held as `aggregation_failed:BadRequest`: Telegram rejected the batch. It is removed even when listed, never sent again. |
| `needs_removed_row` | Held or waiting edit of a container that does not exist yet (a [`member_update`](text-aggregation.md#kinds-of-queue-rows) without `container_id`): the removed row would have created it. Repeated for edits that wait on such an edit in turn. |

A message with files in its text is not removed as `missing_media` or
`rejected_batch`: it may hold the only copy of its other files. If it is listed after
a timeout (below), it is sent again without an external file that is gone.

`--not-delivered` names a text file of queue row ids, one per line: the held
rows found not delivered, checked against the chat just before the clear. The
tool itself does not look in the chat. Only listed rows are sent, in two ways:

* **Caption as text.** A held send of one media file (`send_photo`,
  `send_video`, `send_document` and the like) whose file is gone and whose
  caption has text from the sender becomes a text send of its caption
  (`caption_sent_as_text`). When the chat shows a sender header, a stored
  caption starts with it: a line ending in `:` followed by a newline. For a
  message without text the header is followed by nothing or by the bot's own
  placeholder for the media (the `default_media_prompt` emoji or text, in any
  of the bot's languages). Such a caption, the header (ignoring formatting)
  with only that placeholder or nothing after it, is not sent: the row is
  removed and counted as `caption_header_only`. A caption without a header
  line, such as a one-line text of the sender that ends in `:`, is the
  sender's text and is sent.
* **Sent again.** A send held as uncertain after a timeout or a cut connection
  (`uncertain:TimedOut...` or `uncertain:NetworkError...`) whose media files
  are all still there is released unchanged (`resend`): its hold, attempt and
  failure count are cleared and the bot sends it on its next start. An
  operator hold and a row without media are not released.

Every other row whose file is gone is removed, including a delivered one, whose
caption is already in the chat; such an unlisted removed row with a caption is
counted as `caption_not_sent`. Every other held row stays held. Without
`--not-delivered`, nothing is sent, every row whose file is gone is removed, and
the output says so. Ids in the file that do not name such a row change nothing.
A member of a text batch (an aggregation context other than `boundary`) is
neither converted nor released: it is built again from its batch when sent. A
listed member that would otherwise be sent again stays held and is counted as
`resend_batch_member`.
Take the list after the bot's last stop and do not reuse it once the bot has run: a
send released once that timed out again would be released again by the same list.
A full-content attachment's caption only announces the file, so that row is
removed.

A row that sends its caption keeps its id, chat, topic, position and MsgLog
context; its request becomes `send_message` with the caption as `text` and the
caption's formatting, reply and buttons, without the file or the options only
media take. Its hold is cleared and it must be sent by the bot that attempted it
(`required_sender_bot_id`; the main bot when no auxiliary bot did). A row sent
again keeps its stored request and sender. Both are sent through the normal
queue and mapped in MsgLog like any sent row; rows ordered behind them wait for
them again.

It never clears an `in_flight` or `sent_pending` row or an unrecognized hold.
If a removed row had in fact been delivered, that message keeps no MsgLog
mapping, as for a send nobody confirmed; if a listed row had in fact been
delivered, its caption, or the whole message, is sent a second time. Every
other row keeps its stored bytes; a link to a removed row becomes void, so a
row that was only ordered behind it is ready. A queue-owned file of a removed
row, or of a row that now sends only its caption, is deleted when no remaining
row names it; while any remaining row's media cannot be read, all files are
kept. External media files are never deleted. The output has counts only: all
rows, removed rows by reason and by operation, `caption_sent_as_text`,
`caption_header_only`, `caption_not_sent`, `resend`, `resend_batch_member`,
kept rows (including those sending a caption or sent again), kept rows that
were ordered behind a removed row (`released`), and deleted files. To undo `--apply`, restore the queue
(`outbound-queue.sqlite3` and `outbound-media/`, or the PostgreSQL queue tables)
from a backup taken before it.

### Refused changes

A change that the state of a row does not allow is never made, and the row keeps its
bytes. In particular the bot never replaces a hold with another one; only `hold_send`
can, and only an `uncertain:` hold. These messages report a refused change:

| Message | Meaning |
|---|---|
| `Queue row 12 is invalid_payload; hold_uncertain is not allowed there, so the row was left unchanged.` | ETM treats this as a database error: the worker stops, and ETM with it (see [Log lines of the outbound worker](#log-lines-of-the-outbound-worker)). |
| `Send attempt not released: ...`, `Failed send not counted: ...`, `... its receipt reconciliation was not deferred.` | Logged only; delivery goes on. |
| `Only a held, unconfirmed send can be confirmed.` | `/confirm_send` was given a row that is not held. |
| `This batch was never sent to Telegram as one message, so no reply can confirm it. It stays held and no data was changed.` | `/confirm_send` was given a batch of aggregated text that was never sent. |
| `Hold failed: This row is already held as <hold>; no data changed` | `hold_send` was given a row that is held for another reason. |

## Order within a topic

The rows of one chat and topic are sent one after another, oldest first; only a call
whose caller waits for the answer goes ahead of the others. No row waits for a held
row or for a [low-priority](#low-priority) one.

A row that fails 3 times in a row stops holding back the later ones. The log then
shows `Queue row N for chat C failed 3 attempts in a row; later rows no longer wait
for it. It keeps retrying and is delivered late if a retry succeeds.` It is still
retried after a backoff. If it succeeds, it appears in the chat after the messages
that overtook it; nothing is dropped. A failed attempt is a send that failed with a
retryable error (a connection that never reached Telegram, a chat migration) or a
failed media acquisition. Telegram flood waits (`RetryAfter`) are not counted, and
neither are waits for a bot, a rate limit or a worker slot, since nothing was attempted.

Some later rows need the Telegram message of the failing row, so they go on waiting
for it: an edit or removal in a combined message (an aggregated container), new texts
for a combined message that the failing row sends, and another output of a source
message that it carries. Rows ordered behind such a row wait too. The other rows of
the chat are sent.

## During a stop

A stop first hands the messages from Telegram on to the slaves. Then it waits for the
sends that are running at that moment, for 5 minutes at most. Messages from the slaves
are still taken and sent meanwhile, but no other video, file, audio, GIF or media group
starts; it stays queued for the next start. A file in a combined message, in a message
built from [parts](text-aggregation.md#messages-in-parts) or in an edit is not kept back:
it can still start. After the wait, ETM takes no more messages, and what still runs gets
5 more seconds. What is cut then is settled at the next start (see
[After a restart](#after-a-restart)).

The slaves have 5 minutes to take the messages from Telegram. Each message left after
that gets a reply in its chat. One that was still waiting was not sent and can be sent
again. The one that was just being sent may have arrived, so the reply asks to check the
remote chat first; an edit gets the same reply. A reply that cannot go out during the
stop goes out after the next start.

## After a restart

When the queue opens, ETM settles every send and edit that a restart or a host reboot
interrupted, so the rows after it are not kept waiting:

* A send whose upload was cut is sent again, however often that happens: the Bot API
  server posts nothing before it has the whole upload. Its `hold_reason` was
  `upload started`.
* A send whose upload was complete is most likely in the chat. It is held with its files
  as `uncertain:TimedOut/Restart`, with the `hold_reason` `upload complete`. ETM does not
  know its message in the chat, so replies to it and its recall do not work. If it is in
  the chat, reply to it with `/confirm_send ROW_ID`. If it is not, list the row for
  `clear_unsendable --not-delivered`. That does not release a combined message, a message
  built from parts, or a message that left a combined one: its row stays held and is
  counted as `resend_batch_member`.
* Any other send (a text, a file sent by its ID, or one cut before its upload started) is
  sent once more, as after a lost answer. One that was already tried once, or that its
  caller waited for, is held as `uncertain:TimedOut/Restart` instead, and
  `/confirm_send` resolves it.
* An edit is sent again, also one that appends messages to a combined message. If
  Telegram had already applied it, its answer "message is not modified" counts as
  delivered. After a second lost answer the edit is held or dropped as described at
  the top of this guide.

Each such row logs `Queue row N for chat C (operation) was interrupted by a restart
while sending; ...`. The line says whether it was held or sent again.

## Low priority

`priority` is 1 for a call whose caller waits for the answer, 0 for the other
messages and -1 for a message that nothing has to wait for: a picture that QQ marks
as a sticker, still or GIF, and a file or video of 100 MB or more
(`SlaveMessageProcessor.LOW_FILE_BYTES`). The deletion of the "pinned a message" line
after a topic's picture is pinned has it too. Such a row

* is sent beside its topic's other rows and beside other low rows. A sticker that is
  still being made, a GIF that Telegram refuses for now and a long upload hold up
  nothing, and later messages may stand above them;
* waits for the older messages of its topic that are not low, so it never stands above
  one, unless that message is held or failing;
* leaves half of the worker slots to the other rows. It also leaves them the last 6 of
  the 18 messages a minute that each bot may send to a chat (`LOW_ROW_SPARE_SENDS`), and
  the bot that sends the source's other messages is not its first choice. In a chat that
  is always busy, one low row a minute (`LOW_PATIENCE_SECONDS`) goes ahead of the others
  and may use those last messages;
* is retried, sent once more and held like a row of priority 0. But after a lost answer
  only the row waits for a minute; its sender goes on with the chat's other messages.

What arrives for such a message before it is out:

* A recall withdraws a row that waits. For a row being sent, it is queued behind it as an
  edit that marks the message as removed once it is out, also after a restart. If the row
  ends held, the edit is held too (`aggregation_failed`).
* An edit that brings its file takes the place of a row that waits. An edit without a file
  or of a row being sent is lost, with `This message is still being sent, so an edit of it
  is lost.` in the log.
* A reply is sent at once and quotes nothing in Telegram.
* A reaction is lost if the message is not out within 2 seconds, with `Trying to update
  reactions of message, but message is not found in database.` in the log.

The table of an earlier version refuses -1. It is changed once, without a change to its
rows: on PostgreSQL at database startup, with one `ALTER TABLE` that waits at most 3
seconds for the table (if a reader such as `pg_dump` keeps it longer, the startup fails
and changes nothing), and on SQLite by a copy of the table when the queue opens.

An earlier version runs on the changed table, but it does not know low rows: after a
flood wait or a failed connection it does not try one again, and either holds it as
`aggregation_failed` or removes it, and it holds one whose answer was lost or that a
restart interrupted at once. So go back to an earlier version only when no low row waits:

```sql
SELECT COUNT(*) FROM outbound_queue WHERE priority < 0 AND delivery_hold IS NULL;
```
