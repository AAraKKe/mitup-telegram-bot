---
name: api-wrapper
description: Telegram API wrapper conventions. Auto-load when using TelegramApiWrapper, BotAdapter, ContextOrBotAdapter, or sending/editing messages.
user-invocable: false
---

# Telegram API Wrapper

The API abstraction layer lives in `libs/telegram/mitup_bot/api_wrapper.py`. It decouples handler logic from raw Telegram Bot API calls and provides a consistent interface for both handler and non-handler contexts.

## Architecture

### `TelegramApiWrapper` (Protocol)

Defines the interface that all API implementations must satisfy. Handlers and views interact only with this protocol.

### `TelegramApi` (Implementation)

The concrete implementation. Requires an `adapter` (conforming to `ContextOrBotAdapter`) to be set before use. All outbound calls go through the adapter's `bot` property.

### `ContextOrBotAdapter` (Protocol)

Defined in `protocols.py`. Requires `bot`, `emit_metric()`, and `flush_metrics()`. Two conforming types exist:

| Adapter | Context | Metrics |
|---------|---------|---------|
| `MitupContext` | Handler execution (full PTB context) | Full metrics emission |
| `BotAdapter` | Lambda/CLI (bare `ExtBot`) | Metrics via provided `MetricsClient` |

## Usage in handlers

Always access the API through `context.api`:

```python
await context.api.send_message(update, view)
await context.api.edit_message(update, view)
await context.api.answer_callback_query(update, text, show_alert=False)
```

Never call `context.bot.*` directly — this bypasses error handling, timing metrics, and the abstraction layer.

## Network failure retry

Every send, edit, deletion and query answer, immediate or drained after commit, runs inside `invoke_with_network_retry`, which wraps the whole `invoke()` (the custom-emoji retry and the rate limiter sit inside it). The chat-administration methods, `send_rich_payload`, `send_draft` and `close_callback_query` call Telegram once. Telegram has no idempotency key, so a failure that may already have been applied can only be retried when a second delivery is harmless. Every call therefore declares an `idempotent` flag where the method is known (the drain sees an opaque closure and cannot tell an edit from a send): edits, markup clears, deletions and query answers are idempotent, every send is not. A `NetworkError` is retried up to `TELEGRAM_CALL_ATTEMPTS` times, waiting `TELEGRAM_CALL_RETRY_BACKOFF_SECONDS` doubled per retry, when `network_retry_reason` names a reason:

- `connect_failure`: the failure proves the request never left this process, because its `__cause__` is one of `CONNECT_FAILURE_CAUSES` (PTB wraps httpx errors and keeps the original as `__cause__`); or
- `idempotent_call`: the call is idempotent.

A read timeout on a send is therefore **never** retried: Telegram may have delivered it. `BadRequest` (a `NetworkError` subclass) is a permanent answer and never retried, and neither is anything outside `NetworkError`, `InactiveUserInteraction` included. Each retry logs one warning, `Retrying Telegram call after network failure`, with `telegram_call`, `attempt` and that `reason`. The failure line (`Telegram call failed`, or the drain's own) is written once, after the last attempt.

On the immediate path, a full outage costs the user every attempt plus the backoff before the error screen appears. New api methods must pass `idempotent=True` only when repeating the call cannot deliver anything twice; the default is the safe answer.

## The commit-aware outbox (write mode)

Under the write lifecycle — `db.begin_write(api)` directly, or `@with_session(write=True)` in handlers (see the `database` skill) — the api runs in **capture mode**: every `api.*` call enqueues a `QueuedApiCall` onto an `ApiOutbox` instead of executing, and the lifecycle drains the queue in order after the transaction commits. Callers keep their linear style — only execution time moves.

Capture rules baked into `TelegramApi`:

- Queue entries carry **plain data snapshotted at enqueue time** (chat ids, message ids, rendered view content). `update_meeting_messages` renders each stored message into a `MeetingMessageEdit` payload at enqueue; the button persistence (`message.buttons.keyboard = ...`) happens then too, inside the transaction. Nothing reads ORM objects or the session during the drain.
- A rendered card whose digest matches the one stored on its `Message` row is **not queued at all** — see [The render digest](#the-render-digest).
- Argument validation (missing chat/query, view resolution) also happens at enqueue, inside the transaction, so programming errors fail early and abort.
- `send_messages_to_users` rejects its result callbacks under capture (they would mutate ORM objects after commit and be lost) — callers needing them must use `immediate`.
- `context.api.immediate.X(...)` executes right away, inside the open transaction; its failure aborts the transaction. Keep it rare and greppable.

### Post-commit error semantics

By the time the drain runs, the DB state is committed and correct — a failing queued call is a **partial rendering failure**, never a reason to touch the DB, stop unrelated deliveries, or tell the user their action failed. **`execute_queued` never raises**: nothing it hits reaches the global error handler, so the user keeps the success screen the handler already rendered (at worst one of their cards stays stale). Each call is isolated:

- `InactiveUserInteraction` (blocked bot / deleted account) → the tg user id is recorded on the outbox; the lifecycle's reconcile transaction marks the user inactive (emitting `INACTIVE_USER_SET`). The drain continues.
- BadRequest "message is not modified" → success (two updates can render identical content under concurrency).
- A tap too old to answer → success (see [A tap too old to answer](#a-tap-too-old-to-answer)).
- Any other per-call exception, network ones included → logged with the queued call name and its payload (sizes, ids and callback data, never rendered text or labels), plus a `PostCommitApiFault` metric via the adapter, and the drain continues: the remaining entries are independent deliveries to other chats. `log_telegram_failure` writes that line and `Telegram call failed`: `warning` with a `reason` and no traceback for a raw refusal from a private chat (`unreachable_caller_reason`), `error` with its traceback for everything else, a group's refusal included. It never emits the aggregate `Fault`: that is the invocation outcome, the handler is still on its way to completing normally, and a second writer on the shared EMF logger turns the datapoint into an array (see the `monitoring` skill).
- The drain logs its outcome once (`queued` / `sent` / `failed` / `abandoned` / `skipped_inline_edits` / `inline_edit_timeouts`).

#### The circuit breaker

With short timeouts and a widely-shared meeting, a dead network would otherwise cost one timeout per remaining delivery inside the handler. After `DRAIN_NETWORK_FAILURE_LIMIT` **consecutive** network failures the drain abandons the rest of the queue and logs the abandoned call names. Any non-network outcome (including an unreachable user or an unchanged message — both reached Telegram) resets the counter. The reconcile fix-ups collected before the abort are still applied.

#### Slow inline edits

Telegram can take far longer to edit an inline message than to answer anything else, so one slow shared card says nothing about the network. An inline edit (`QueuedApiCall.inline_message_id` is set) that runs out of attempts on read timeouts neither adds to nor clears the consecutive-failure count. After `DRAIN_INLINE_EDIT_TIMEOUT_LIMIT` of them in one drain, the remaining inline edits are skipped and every other call still runs. The skipped edits go on their own warning line by `inline_message_id`, because `abandoned` names only what a dead network cut off. Connect, write and pool timeouts count as network failures as usual; only `__cause__` tells them apart.

The two limits add up: inline edits that use all their attempts, then network failures, can run a drain past `background_job_timeout_seconds`, and the job is then cancelled and counted as failed. The next render repairs the cards it missed.

### The reconcile transaction

Fan-out execution can discover DB fix-ups: messages deleted by users (`dead_message_ids`), unreachable users (`inactive_tg_user_ids`) and the cards Telegram confirmed (`confirmed_render_digests`, see [The render digest](#the-render-digest)). The write lifecycle applies them in one short follow-up transaction after the drain — never interleave ad-hoc API-then-DB writes in a caller; record onto the outbox instead. The reconcile owns the dead-message cleanup for every caller: `update_single_meeting_message`/`update_meeting_messages` take no session, and in immediate mode a dead message only emits its metric (the stale row is picked up by the next write-mode fan-out).

### The render digest

Each `Message` row carries the digest of the payload Telegram last confirmed for that card (`MeetingMessageEdit.digest`: the post-cap text, entities and reply markup). Under capture, `update_single_meeting_message` renders the card, compares, and **queues nothing when the digest matches** — the edit would only earn a "message is not modified" answer, and that round trip counts against the bot-wide flood limit like any other.

The invariant that makes the skip safe is that the digest advances **only on a confirmed delivery**: the drain records it for a success and for the suppressed "not modified" 400 (the content is on Telegram either way), and records nothing for a failure, a timeout or a dead message. A card whose edit failed therefore keeps the digest of what is actually on Telegram, so the next render mismatches and repairs it. A `NULL` digest — every row before its first confirmed delivery — never matches, so the card is always edited.

The digest describes what was rendered, not what Telegram displays: `retry_without_custom_emoji` can strip entities on the way out. That is benign; the next differing render converges. Immediate mode has no drain to confirm a delivery and edits unconditionally.

## Usage outside handlers (lambdas, CLI)

Use `BotAdapter` to wrap a bare `ExtBot`:

```python
from mitup_bot.api_wrapper import build_api

api = build_api(bot)  # bot is an ExtBot instance
await api.send_message_to_user(user, view)
```

Or construct manually:

```python
from mitup_bot.api_wrapper import TelegramApi, BotAdapter

adapter = BotAdapter(bot, metrics_client)
api = TelegramApi()
api.adapter = adapter
```

`BotAdapter` requires a `MetricsClient` to emit metrics. For convenience, `build_api(bare_ext_bot)` defaults to `NullBackend` when you don't need metrics (see the `monitoring` reference skill).

A non-handler broadcast (mutate state, then fan out) wraps each critical section in `async with db.begin_write(api)` to get the same capture → commit → drain → reconcile lifecycle as write-mode handlers — see the `database` skill.

## Key methods

| Method | Purpose |
|--------|---------|
| `send_message()` | Send a new message to the chat from the update |
| `send_message_to_user()` | Send a message to a user by their `tg_user_id` |
| `send_messages_to_users()` | Batch send to multiple users with error handling |
| `edit_message()` | Edit an existing message (handles inline messages too) |
| `delete_message()` | Remove the message an update was tapped on, answering whether Telegram took it |
| `answer_inline_query()` | Respond to an inline query with results (`cache_time` defaults to 60s; pass `0` for dynamic results) |
| `answer_callback_query()` | Acknowledge a button press (skipped when Telegram already accepted an answer to that tap or refused it as too old; an answer only queued does not count), optionally with a notice or a `url` to open (Telegram lets any bot open only a `t.me/<bot>?start=` link) |
| `close_callback_query()` | The registry's empty answer (see "Who answers a tap" in the `handler-conventions` skill). Unlike `answer_callback_query()`, it is never queued, skips a closed tap without a log line and raises nothing when Telegram fails |
| `update_single_meeting_message()` | Update one stored meeting message |
| `update_meeting_messages()` | Broadcast meeting state to all stored messages |
| `notify_users_promoted_from_waiting_list()` | Notify users promoted from waiting list |

Beside them, the module-level `replace_message(api, update, view)` puts *view* where the tapped
message was: it deletes that message and hands the view to the background worker under
`screen_replacement_strategy`, whose hold lets the client's dissolve animation play out before the
view lands without holding the request, and edits instead once `message_is_deletable` reads the message as past the 48 hour
window Telegram allows or as addressed by `inline_message_id`. A screen that answers a destructive
tap uses it rather than calling the three methods itself.

## Error handling patterns

### Inactive user detection

`send_message_to_user()` catches `Forbidden` and `BadRequest` naming "chat not found", logs `Private message to user refused` with the `reason` from `UnreachableCallerReason` (bot blocked, chat never opened, account gone), and raises `InactiveUserInteraction` carrying it. When they are the one who tapped, the error handler answers the tap with why, then it marks them inactive in the database.

`send_messages_to_users()` handles this internally — inactive users are marked directly without propagating exceptions, so batch sends don't fail on individual user errors.

It classifies every recipient and runs **exactly one** callback per user: `on_success` when the message landed, `on_unreachable` when the user blocked the bot or no longer exists, `on_error` for anything else. A caller that only passes `on_success` therefore learns nothing about the other two outcomes — pass `on_unreachable` whenever an undeliverable notice must still drive a decision (e.g. a cleanup job that has to reach a terminal state rather than re-nominating the same row on every run).

### Edit error suppression

All edit operations route through the shared suppression logic (`handle_edit_errors()` for update-based edits, the `MeetingMessageEdit` executor for meeting-message fan-outs), which handles:

- **"Message is not modified"** — silently ignored (content unchanged, no-op)
- **"Message to edit not found" / "Message_id_invalid"** — message deleted by user; `MESSAGE_DELETED` is emitted and the stale `Message` DB record is removed via the outbox reconcile transaction (write mode only — immediate mode just emits the metric)
- **`Forbidden` on a meeting-message fan-out edit** — the chat is unreachable (user blocked the bot, deactivated their account, or the bot lost group access); same dead-message treatment: `MESSAGE_DELETED` plus the reconcile removal. `handle_edit_errors()` does not catch `Forbidden` — update-based edits answer a live interaction, where it cannot occur.

The suppressed patterns are compiled regexes defined inside `libs/telegram/mitup_bot/api_wrapper.py` (grep for `_ERROR_PATTERNS` / `_ERRORS_TO_IGNORE_PATTERNS` to see the current list — the exact names and set of patterns change as Telegram's error strings evolve). Do not add custom try/except blocks for these cases — extend the regex list in that module instead.

### A tap too old to answer

Telegram refuses the answer to a tap the bot reaches about a minute late ("query is too old").
`answer_callback_query()` logs one warning, `Callback query answer refused` with `reason="callback_query_too_old"`,
and returns normally, immediate or queued, so callers never handle it. Returning therefore does not prove the user
saw the answer. Any other refusal raises, and so does an inline query that is too old. `close_callback_query()`
logs the same warning when the empty answer is the one refused as too old.

### Meeting message broadcast

`update_meeting_messages()` iterates all `Message` records linked to a `Meetup` and updates each via `update_single_meeting_message()`. It supports:

- `skip_current` — skip the message from the current update (useful when the current message is already being edited differently)
- `was_deleted` — show "meeting has been deleted" text
- `has_finished` — show "meeting has finished" text with no buttons
- `current_message` — update this message first for faster perceived responsiveness

## Timing metrics

The wrapper emits none. `TelegramApiTime`/`TelegramApiFault` are emitted per HTTP round-trip by
`InstrumentedHTTPXRequest` in `libs/telegram/mitup_bot/request.py`, which sits below the rate
limiter, the custom-emoji retry and the network retry, so a rate-limiter retry, a custom-emoji
retry and each network-retry attempt (immediate or in the post-commit drain) get their own sample
and their own log line, and the calls that bypass the wrapper entirely are covered too. One wrapper operation is 0..N round-trips;
never time one. See the `monitoring` skill for the token rule the instrumentation enforces.
