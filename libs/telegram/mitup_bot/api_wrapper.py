import datetime as dt
import json
import re
import warnings
from asyncio import gather, sleep
from collections.abc import Callable, Coroutine, Hashable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from enum import Enum, StrEnum, auto
from functools import partial
from hashlib import sha256
from time import perf_counter
from typing import TYPE_CHECKING, Any, Protocol, cast

import httpx
import structlog
from telegram import (
    CallbackQuery,
    Chat,
    ChatMember,
    ChatMemberRestricted,
    InlineQuery,
    InlineQueryResultsButton,
    Message,
    Update,
)
from telegram.constants import ChatMemberStatus
from telegram.error import BadRequest, Forbidden, NetworkError, TelegramError
from telegram.ext import ExtBot
from telegram.warnings import PTBUserWarning

from mitup_bot.callback_data import CodeCallbackData
from mitup_bot.exceptions import (
    AnswerInlineQueryError,
    CallbackQueryTextTooLong,
    InactiveUserInteraction,
    NoMessageAvailable,
    UnreachableCallerReason,
)
from mitup_bot.keyboards import Keyboard
from mitup_bot.models import Meetup, User
from mitup_bot.models import Message as MessageModel
from mitup_bot.models.joined_users import JoinedUsers
from mitup_bot.models.users import InactiveReason
from mitup_bot.monitoring import MetricKey
from mitup_bot.monitoring.client import MetricsClient
from mitup_bot.monitoring.outbound import qualified_type
from mitup_bot.monitoring.units import MetricUnit
from mitup_bot.protocols import ContextOrBotAdapter
from mitup_bot.utils import MeetingDisplayMessages, MeetingJoinMessages
from mitup_bot.utils.entities import FormattedText
from mitup_bot.utils.rich_message import (
    RichContent,
    RichMessagePayload,
    RichPhoto,
    as_rich_content,
    carries_custom_emoji_markup,
    without_custom_emoji_content,
    without_custom_emoji_markup,
)
from mitup_bot.views import InlineResultsButton, MitupInlineView, MitupView
from mitup_bot.views import meeting as meeting_views
from mitup_bot.views.meeting_text import title_content

CHAT_NOT_FOUND_ERROR_PATTERN = re.compile(r"Chat not found", re.IGNORECASE)
# The two Forbidden answers to a private send that are not a block: the user never opened the bot's
# chat, or deleted their account.
CONVERSATION_NOT_STARTED_ERROR_PATTERN = re.compile(r"can't initiate conversation", re.IGNORECASE)
USER_DEACTIVATED_ERROR_PATTERN = re.compile(r"user is deactivated", re.IGNORECASE)
QUERY_TOO_OLD_ERROR_PATTERN = re.compile(r"query is too old", re.IGNORECASE)
MESSAGE_NOT_FOUND_ERROR_PATTERNS = [
    re.compile(r"Message_id_invalid"),
    re.compile(r"Message to edit not found"),
    # The whole chat is unknown to the bot (private chat deleted, bot kicked from the group):
    # the stored message can never be edited again, so it gets the same dead-message treatment.
    CHAT_NOT_FOUND_ERROR_PATTERN,
]
EDIT_MESSAGE_ERRORS_TO_IGNORE_PATTERNS = [re.compile(r"Message is not modified")]
# A message Telegram will not remove: already gone, or past the window a bot may delete its
# own messages in. Both leave the chat as the caller wanted it, so neither raises.
MESSAGE_NOT_DELETED_ERROR_PATTERNS = [
    re.compile(r"message to delete not found", re.IGNORECASE),
    re.compile(r"message can't be deleted", re.IGNORECASE),
]
# Sending custom_emoji entities requires the bot owner's Telegram Premium; when that lapses
# Telegram rejects the whole call. Matched conservatively: only errors that name the entity.
CUSTOM_EMOJI_REJECTION_PATTERN = re.compile(r"custom[ _]emoji", re.IGNORECASE)

log = structlog.get_logger(__name__)

PRIVATE_MESSAGE_REFUSED_EVENT = "Private message to user refused"

# Telegram Bot API hard limit for answerCallbackQuery text.
CALLBACK_QUERY_TEXT_LIMIT = 200

# Sends, edits, deletions and query answers, immediate or queued, are attempted up to this many
# times on a network failure that is safe to repeat, waiting the backoff doubled per retry.
TELEGRAM_CALL_ATTEMPTS = 3
TELEGRAM_CALL_RETRY_BACKOFF_SECONDS = 0.25
# The post-commit drain stops once the network looks dead: the user's action is already committed.
DRAIN_NETWORK_FAILURE_LIMIT = 3
# Telegram can be slow on one inline message while answering everything else, so an inline edit that
# runs out of attempts on read timeouts leaves the network count alone. After this many the drain
# skips its remaining inline edits and still runs every other call.
DRAIN_INLINE_EDIT_TIMEOUT_LIMIT = 3

# httpx failures raised before any byte of the request left this process. PTB wraps every httpx
# transport error in NetworkError (or TimedOut) and keeps the original as __cause__, which is the
# only place the distinction survives.
CONNECT_FAILURE_CAUSES = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

# How an edit addresses its message: (chat_id, message_id, inline_message_id). A card in a chat
# fills the first pair, one in an inline result the last field.
type EditTarget = tuple[int | None, int | None, str | None]


if TYPE_CHECKING:
    from mitup_bot.card_refresh import RefreshQueue


@dataclass(frozen=True)
class UpdateGuards:
    """The Update-field validators the api resolves before sending: pull the chat, inline
    query, or callback query off an incoming Update, raising the app's guard errors when a
    field is missing. Injected at startup (`set_update_guards`) so this rendering layer stays
    free of the guards/handlers layer, which lives in the root package."""

    chat: Callable[[Update], Chat]
    valid_inline_query: Callable[[Update], InlineQuery]
    valid_callback_query: Callable[[Update], CallbackQuery]


class UpdateGuardsNotRegisteredError(RuntimeError):
    def __init__(self):
        super().__init__(
            "No update guards have been registered. See mitup_bot.api_wrapper.set_update_guards for information."
        )


__update_guards: UpdateGuards | None = None


def set_update_guards(guards: UpdateGuards):
    """Register the Update-field validators the api uses before sending. Every process entry
    point that sends through the api wires this once at startup (see mitup_bot.api_guards),
    mirroring the db reconciler registration in mitup_bot.reconcile."""
    global __update_guards
    __update_guards = guards


def get_update_guards() -> UpdateGuards:
    if __update_guards is None:
        raise UpdateGuardsNotRegisteredError()
    return __update_guards


# --- The outbound transport ---
# Message bodies travel as rich messages, whose formatting is html inside the request body. PTB
# models neither the `send_rich_message` method nor the `rich_message` parameter of an edit, so
# both go out as raw requests.
SEND_RICH_MESSAGE_ENDPOINT = "send_rich_message"
SEND_RICH_MESSAGE_DRAFT_ENDPOINT = "send_rich_message_draft"
EDIT_MESSAGE_TEXT_ENDPOINT = "edit_message_text"
ANSWER_INLINE_QUERY_ENDPOINT = "answer_inline_query"

# The endpoints PTB models that this module reaches raw anyway, because the rich form of each
# carries a parameter PTB's signature has no place for. `send_rich_message` is not among them:
# PTB models no such method, so it draws no advice.
MODELLED_ENDPOINTS = (EDIT_MESSAGE_TEXT_ENDPOINT, ANSWER_INLINE_QUERY_ENDPOINT)


def modelled_endpoint_advisory(endpoint: str) -> str:
    """The exact advisory PTB raises when `do_api_request` is handed an endpoint it also models
    (`Bot._warn` in telegram._bot)."""
    return f"Please use 'Bot.{endpoint}' instead of 'Bot.do_api_request(\"{endpoint}\", ...)'"


def silence_modelled_endpoint_advisory():
    """Install the process filters hiding PTB's advice to call its own method for each endpoint
    this module reaches raw.

    Matched on the exact advisory text rather than on `PTBUserWarning` as a whole, because the
    filters live for the life of the process: every other warning of that category still has to
    reach whoever is listening. Nothing but this module reaches those endpoints through
    `do_api_request`, so the filters hide only calls it makes.
    """
    for endpoint in MODELLED_ENDPOINTS:
        warnings.filterwarnings(
            "ignore", message=re.escape(modelled_endpoint_advisory(endpoint)), category=PTBUserWarning
        )


def edit_target_api_kwargs(target: EditTarget) -> dict[str, Any]:
    """The identifiers a raw edit addresses its message with: the inline message id when the card
    lives in an inline result, otherwise the chat and message pair."""
    chat_id, message_id, inline_message_id = target
    if inline_message_id is not None:
        return {"inline_message_id": inline_message_id}
    return {"chat_id": chat_id, "message_id": message_id}


@dataclass
class QueuedApiCall:
    """A Telegram call captured during a write-mode handler, to be executed after commit.

    ``invoke`` is a zero-argument closure over plain data (chat ids, message ids, rendered
    view content) snapshotted at enqueue time — it must never touch the session or trigger
    an ORM load when awaited. ``payload`` is a loggable snapshot of what the call sends
    (chat/message ids, text, markup) so a post-commit failure reports what it attempted.

    ``idempotent`` says whether repeating the call can deliver anything twice. Telegram offers
    no idempotency key, so the network retry reads this flag before repeating a failure that may
    already have been applied: an edit repeats harmlessly ("message is not modified" is swallowed),
    a send would post the message a second time. The closure is opaque by drain time, so only the
    enqueue site can answer this — it defaults to the safe answer.

    ``inline_message_id`` is set on an edit addressed that way, which the drain limits on its own.
    """

    name: str
    invoke: Callable[[], Coroutine[Any, Any, object]]
    payload: dict[str, Any] = field(default_factory=dict)
    idempotent: bool = False
    inline_message_id: str | None = None


# Submits with equal keys merge into one background job.
type JobKey = tuple[Hashable, ...]


@dataclass(frozen=True)
class OutboxStrategy:
    """Key and hold for a job handed to the background worker.

    Submits with the same *key* merge into one job. The worker runs that job once *hold_seconds*
    have passed with no new submit under the key.
    """

    key: JobKey
    hold_seconds: float = 0.0


class JobKind(StrEnum):
    """The kind of background job, logged as `job_kind`."""

    MEETING_REFRESH = auto()
    KEYED_SEND = auto()


def meeting_job_key(meeting_id: int) -> JobKey:
    """The key every refresh of one meeting shares."""
    return ("meeting", meeting_id)


@dataclass(frozen=True)
class MeetingRefresh:
    """One meeting's cards to re-render in the background, optionally leaving a single card alone.

    `skip_message_db_id` names the card the submitting invocation already rendered itself.
    `message_db_ids` is the scope: the cards this refresh covers, or None for every card the
    meeting still tracks. It travels with the job so the render at execution time draws the set the
    submitter reasoned about rather than whatever the meeting holds by then.
    `origin_update_id` names the update whose commit queued the refresh: the worker runs under no
    update of its own, so this is the only way its lines pivot back to the interaction behind them.
    `coalesced` counts the later submits that merged into this job and `attempt` numbers the
    executions of it.
    """

    meeting_id: int
    skip_message_db_id: int | None = None
    message_db_ids: frozenset[int] | None = None
    origin_update_id: int | None = None
    hold_seconds: float = 0.0
    coalesced: int = 0
    attempt: int = 1
    # Monotonic, so the wait it measures survives a clock adjustment. Out of the equality because
    # two refreshes naming the same cards are the same job whenever either of them was made.
    enqueued_at: float = field(default_factory=perf_counter, compare=False)
    # When the hold started counting. Every submit merged into this job resets it to now.
    hold_since: float = field(default_factory=perf_counter, compare=False)

    @property
    def kind(self) -> JobKind:
        return JobKind.MEETING_REFRESH

    @property
    def key(self) -> JobKey:
        return meeting_job_key(self.meeting_id)


@dataclass(frozen=True)
class KeyedSend:
    """One rendered message for the background worker to send.

    A later submit under the same key replaces the payload, so a burst of updates leaves one
    message in the chat: the last rendered one, which already reflects every earlier change.
    """

    key: JobKey
    chat_id: int
    payload: RichMessagePayload
    origin_update_id: int | None = None
    hold_seconds: float = 0.0
    coalesced: int = 0
    attempt: int = 1
    enqueued_at: float = field(default_factory=perf_counter, compare=False)
    hold_since: float = field(default_factory=perf_counter, compare=False)

    @property
    def kind(self) -> JobKind:
        return JobKind.KEYED_SEND


type BackgroundJob = MeetingRefresh | KeyedSend


@dataclass
class ApiOutbox:
    """Queued Telegram calls plus the DB fix-ups their execution discovers.

    The fix-ups (`dead_message_ids`, `inactive_tg_user_ids`, `confirmed_render_digests`) are
    filled while the queue drains — after the caller's transaction committed — and applied by
    the write lifecycle in a short follow-up transaction (see ``db.begin_write``).

    `confirmed_render_digests` maps a `Message` row id to the digest of the payload Telegram
    accepted for it. Only a confirmed delivery lands here, which is what lets a card whose edit
    failed keep the digest of what is actually on Telegram and be repaired by the next render.

    `meeting_refreshes` holds the fan-outs this invocation handed to the background worker rather
    than drawing itself. They are recorded inside the transaction and submitted by
    `execute_queued` strictly after it commits, because the job re-reads the meeting.
    """

    calls: list[QueuedApiCall] = field(default_factory=list)
    dead_message_ids: list[int] = field(default_factory=list)
    inactive_tg_user_ids: list[int] = field(default_factory=list)
    confirmed_render_digests: dict[int, str] = field(default_factory=dict)
    meeting_refreshes: list[MeetingRefresh] = field(default_factory=list)


class DrainOutcome(Enum):
    """How one queued call ended. `SENT` covers the calls Telegram accepted plus the expected
    business answers (an unreachable user, an unchanged message): those reached Telegram, so
    they say nothing about connectivity."""

    SENT = auto()
    FAILED = auto()
    NETWORK_FAILED = auto()
    INLINE_EDIT_TIMED_OUT = auto()


@dataclass
class DrainReport:
    """Running tally of one post-commit drain, reported when it finishes."""

    queued: int
    sent: int = 0
    failed: int = 0
    consecutive_network_failures: int = 0
    inline_edit_timeouts: int = 0
    abandoned: list[str] = field(default_factory=list)
    skipped_inline_message_ids: list[str] = field(default_factory=list)

    def record(self, outcome: DrainOutcome):
        if outcome is DrainOutcome.SENT:
            self.sent += 1
        else:
            self.failed += 1
        if outcome is DrainOutcome.INLINE_EDIT_TIMED_OUT:
            self.inline_edit_timeouts += 1
            return
        self.consecutive_network_failures = (
            self.consecutive_network_failures + 1 if outcome is DrainOutcome.NETWORK_FAILED else 0
        )

    @property
    def network_is_dead(self) -> bool:
        return self.consecutive_network_failures >= DRAIN_NETWORK_FAILURE_LIMIT

    @property
    def inline_edits_are_stalled(self) -> bool:
        return self.inline_edit_timeouts >= DRAIN_INLINE_EDIT_TIMEOUT_LIMIT


def failure_never_reached_telegram(error: BaseException) -> bool:
    """Whether a network failure happened before the request went on the wire.

    Only a failure to establish the connection proves Telegram never saw the call; a read
    timeout or a mid-flight transport error leaves it unknown whether the call was applied.
    """
    return isinstance(error.__cause__, CONNECT_FAILURE_CAUSES)


class NetworkRetryReason(StrEnum):
    CONNECT_FAILURE = auto()
    IDEMPOTENT_CALL = auto()


def network_retry_reason(error: NetworkError, idempotent: bool) -> NetworkRetryReason | None:
    """Why repeating a call after *error* is safe, or None when Telegram may already have applied it
    and a second delivery would not be harmless."""
    if failure_never_reached_telegram(error):
        return NetworkRetryReason.CONNECT_FAILURE
    if idempotent:
        return NetworkRetryReason.IDEMPOTENT_CALL
    return None


async def invoke_with_network_retry[T](name: str, invoke: Callable[[], Coroutine[Any, Any, T]], idempotent: bool) -> T:
    """Await *invoke*, repeating a network failure that `network_retry_reason` says is safe. A
    `BadRequest` is a `NetworkError` subclass but a permanent answer, so it is never repeated."""
    for attempt in range(1, TELEGRAM_CALL_ATTEMPTS):
        try:
            return await invoke()
        except BadRequest:
            raise
        except NetworkError as error:
            reason = network_retry_reason(error, idempotent)
            if reason is None:
                raise
            log.warning(
                "Retrying Telegram call after network failure",
                telegram_call=name,
                attempt=attempt,
                error=str(error),
                reason=reason.value,
            )
            await sleep(TELEGRAM_CALL_RETRY_BACKOFF_SECONDS * 2 ** (attempt - 1))
    return await invoke()


def network_failure_outcome(queued: QueuedApiCall, error: NetworkError) -> DrainOutcome:
    """Name the failure the drain counts. PTB raises `TimedOut` for the connect, write and pool
    timeouts as well, and only `__cause__` tells a read timeout apart."""
    if queued.inline_message_id is not None and isinstance(error.__cause__, httpx.ReadTimeout):
        return DrainOutcome.INLINE_EDIT_TIMED_OUT
    return DrainOutcome.NETWORK_FAILED


@dataclass(frozen=True)
class MeetingMessageEdit:
    """Plain-data snapshot of one meeting-message edit, rendered at enqueue time."""

    # None when there is no row for the reconcile to update, as for a card whose meeting is being deleted.
    message_db_id: int | None
    chat_id: int | None
    message_id: int | None
    inline_message_id: str | None
    content: RichContent
    keyboard: Keyboard | None
    photos: tuple[RichPhoto, ...] = ()

    @property
    def carries_custom_emoji(self) -> bool:
        """Whether the card holds custom emoji, which Telegram refuses from a bot whose owner has
        no Premium."""
        return carries_custom_emoji_markup(self.content.html)

    def rich_message(self, *, without_custom_emoji: bool = False) -> RichMessagePayload:
        """Render the card into the rich message it is sent as, the same way a view renders.

        An inline-addressed card carries its buttons as a classic keyboard (see `classic_markup`),
        so the payload splits the same way the edit that delivers it does.
        """
        body = without_custom_emoji_content(self.content) if without_custom_emoji else self.content
        return RichMessagePayload.from_content(
            body, self.keyboard, photos=self.photos, inline_addressed=self.inline_message_id is not None
        )

    @property
    def digest(self) -> str:
        """Fingerprint of everything this edit sends, compared against the digest stored on the
        `Message` row so an edit that would change nothing is never sent.

        The fingerprint hashes exactly what goes on the wire, read through `rich_message` as the
        edit itself is: the html, and for an inline-addressed card the classic keyboard riding
        beside it (a keyboard-only change must still edit). It describes what was rendered rather
        than what Telegram ends up displaying, since a custom-emoji retry sends the stripped body,
        leaving the card showing fallback glyphs under the digest of the version that still had
        them. That is benign: the next differing render edits again and converges. A body with no
        html representation raises here, and it could not have been sent either way.
        """
        payload = self.rich_message()
        markup = "" if payload.reply_markup is None else json.dumps(payload.reply_markup, sort_keys=True)
        return sha256((payload.html + markup).encode()).hexdigest()


class BotAdapter:
    """Adapter that wraps an ExtBot with a MetricsClient to conform to ContextOrBotAdapter."""

    def __init__(self, bot: ExtBot, metrics: MetricsClient):
        self._bot = bot
        self._metrics = metrics

    @property
    def bot(self) -> ExtBot:
        return self._bot

    def emit_metric(
        self,
        name: str | MetricKey,
        value: float = 1.0,
        unit: MetricUnit = MetricUnit.COUNT,
        *,
        dimensions: dict[str, str] | None = None,
        properties: dict[str, Any] | None = None,
    ):
        self._metrics.emit(name, value, unit, dimensions=dimensions, properties=properties)

    async def flush_metrics(self):
        await self._metrics.flush()


def build_api(adapter_or_bot: ContextOrBotAdapter | ExtBot) -> TelegramApiWrapper:
    """Build a TelegramApi from an adapter or a bare ExtBot.

    When an ExtBot is passed directly, it is wrapped in a BotAdapter with a NullBackend.
    Prefer constructing BotAdapter(bot, metrics_client) explicitly for real metric emission.

    The api comes back with no refresh queue, which is what makes an out-of-band caller — a CLI
    job, a recurrent event, the background worker itself — draw every meeting card inline.
    """
    from mitup_bot.monitoring.backend import NullBackend

    if isinstance(adapter_or_bot, ExtBot):
        adapter: ContextOrBotAdapter = BotAdapter(adapter_or_bot, MetricsClient(NullBackend()))
    else:
        adapter = adapter_or_bot
    api = TelegramApi()
    api.adapter = adapter
    return api


@asynccontextmanager
async def handle_edit_errors(adapter: ContextOrBotAdapter):
    try:
        yield
    except BadRequest as e:
        # Sometimes the message does not need to be updated but we don't know that in advance
        # ignore the error when it happens
        if any(pattern.findall(e.message) for pattern in EDIT_MESSAGE_ERRORS_TO_IGNORE_PATTERNS):
            return

        # The message was deleted by the user; nothing to edit anymore
        if any(pattern.findall(e.message) for pattern in MESSAGE_NOT_FOUND_ERROR_PATTERNS):
            log.info("Message to edit is gone", reason="message_not_found")
            return
        raise


async def retry_without_custom_emoji[T](
    send: Callable[[bool], Coroutine[Any, Any, T]],
    carries_custom_emoji: bool,
) -> T:
    """Run *send*; when Telegram rejects the custom emoji the message carries, run it once more
    without them so it still goes out with fallback glyphs and its remaining formatting.

    *send* takes the flag to render with and nothing else: dropping the emoji is a rendering
    decision, so it belongs to whatever produces the payload rather than to this retry.
    """
    try:
        return await send(False)
    except BadRequest as error:
        if not carries_custom_emoji or not CUSTOM_EMOJI_REJECTION_PATTERN.search(error.message):
            raise
        log.warning("Custom emoji rejected by Telegram, retrying without them", error=error.message)
        return await send(True)


def view_log_payload(view: MitupView) -> dict[str, Any]:
    """Loggable facts about a rendered view for failure lines: sizes and callback data only.

    The text, the button labels and the filename can hold what users wrote, so none reaches the logs.
    """
    payload = {"text_len": view.message.text_length} | keyboard_log_payload(view.menu)
    if view.document is None:
        return payload
    return payload | {"document_bytes": len(view.document.content)}


def edit_target_log_payload(target: EditTarget) -> dict[str, Any]:
    """Loggable identifiers of an edit target (chat, message, inline message)."""
    chat_id, message_id, inline_message_id = target
    return {"chat_id": chat_id, "message_id": message_id, "inline_message_id": inline_message_id}


def keyboard_log_payload(keyboard: Keyboard | None) -> dict[str, Any]:
    """Loggable facts about a keyboard: its size and the callback data the bot minted.

    Labels, links and inline queries stay out: a label can be a meeting title and a link can carry signed state.
    """
    buttons = [button for row in keyboard or [] for button in row]
    callback_data = [button.callback_data for button in buttons if button.callback_data is not None]
    return {
        "button_rows": len(keyboard or []),
        "button_count": len(buttons),
        # A code is a secret the presser must hold, so only the action and entity around it are logged.
        "callback_data": [
            str(data.derive(code=None) if isinstance(data, CodeCallbackData) else data) for data in callback_data
        ],
    }


def meeting_edit_log_facts(edit: MeetingMessageEdit) -> dict[str, Any]:
    """Loggable identifiers of a meeting-message edit, describing the card by its size and buttons.

    The rendered card is the title, the description and the participants the users wrote.
    """
    return {
        "chat_id": edit.chat_id,
        "message_id": edit.message_id,
        "inline_message_id": edit.inline_message_id,
        "text_len": edit.content.text_length,
    } | keyboard_log_payload(edit.keyboard)


def unreachable_caller_reason(error: Exception) -> UnreachableCallerReason | None:
    """Classify `error` as a refused send into the caller's own chat, or None when it is not one.

    Telegram answers Forbidden for a block, a chat the user never opened and a deleted account, and
    BadRequest for a chat it cannot find; the other "not found" variants (a message to edit or delete)
    are not about the caller and keep faulting.
    """
    if isinstance(error, Forbidden):
        if CONVERSATION_NOT_STARTED_ERROR_PATTERN.search(error.message):
            return UnreachableCallerReason.CONVERSATION_NOT_STARTED
        if USER_DEACTIVATED_ERROR_PATTERN.search(error.message):
            return UnreachableCallerReason.CALLER_CHAT_GONE
        return UnreachableCallerReason.BOT_BLOCKED_BY_USER
    if isinstance(error, BadRequest) and CHAT_NOT_FOUND_ERROR_PATTERN.search(error.message):
        return UnreachableCallerReason.CALLER_CHAT_GONE
    return None


def log_telegram_failure(event: str, error: Exception, payload: dict[str, Any], **fields: Any):
    """Log a failed Telegram call: a refused private chat is a warning, anything else an error.

    Group and channel ids are negative, and an inline message names no chat: a refusal from either
    means the bot wrote somewhere it no longer belongs.
    """
    chat_id = payload.get("chat_id")
    reason = unreachable_caller_reason(error) if chat_id is not None and chat_id > 0 else None
    if reason is None:
        log.error(event, exc_info=error, error_type=qualified_type(error), payload=payload, **fields)
    else:
        log.warning(event, reason=str(reason), payload=payload, **fields)


def resolve_view(view: MitupView | RichContent | str, api_method: str) -> MitupView:
    """Normalize a send/edit argument into a view.

    Telegram caps a rich message on the text it renders, which is checked on the finished payload
    on its way out rather than here: the cap belongs to what is actually sent, buttons included.
    """
    _ = api_method
    return view if isinstance(view, MitupView) else MitupView(as_rich_content(view))


def chat_member_is_present(member: ChatMember) -> bool:
    """Whether a ChatMember counts as currently inside the chat.

    A restricted user is only present when Telegram reports `is_member` — a restricted
    non-member has already left but keeps its restrictions on record.
    """
    if isinstance(member, ChatMemberRestricted):
        return member.is_member
    return member.status in {ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER}


def chat_member_is_admin(member: ChatMember) -> bool:
    """Whether a ChatMember is the chat creator or an administrator (unbannable)."""
    return member.status in {ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR}


def chat_member_is_banned(member: ChatMember) -> bool:
    """Whether a ChatMember has been banned (kicked) from the chat."""
    return member.status == ChatMemberStatus.BANNED


def membership_refusal(error: Forbidden | BadRequest) -> str:
    """Name why a supergroup membership call was refused, as a bounded machine value.

    The two classes mean different things to an operator: `forbidden` says the bot lost its rights
    in the chat (every later call will fail the same way), `bad_request` says this one call was
    rejected — a join request already handled, an unknown user, an unbannable admin.
    """
    return "forbidden" if isinstance(error, Forbidden) else "bad_request"


def edit_target(update: Update) -> EditTarget:
    """Extract (chat_id, message_id, inline_message_id) for an edit from the update."""
    if update.effective_message:
        return update.effective_message.chat.id, update.effective_message.id, None
    if update.callback_query and update.callback_query.inline_message_id:
        return None, None, update.callback_query.inline_message_id
    raise NoMessageAvailable("Cannot edit message, neither message_id nor inline_message_id is available")


# Telegram lets a bot remove its own message in a private chat only while it is under 48 hours old.
MESSAGE_DELETION_WINDOW = dt.timedelta(hours=48)
# How long a client takes to play the dissolve animation on a message the bot removes.
DISSOLVE_ANIMATION_SECONDS = 1.0


def screen_replacement_strategy(chat_id: int) -> OutboxStrategy:
    """The hand-off for the screen that follows a dissolved message in *chat_id*: the worker sends
    it once the animation has played, off the request that answered the tap."""
    return OutboxStrategy(("screen", chat_id), hold_seconds=DISSOLVE_ANIMATION_SECONDS)


def message_is_deletable(update: Update) -> bool:
    """Whether the bot may still remove the message *update* was tapped on.

    A message addressed by `inline_message_id` sits in a chat the bot is not in, and an
    inaccessible one carries the epoch as its date, so both read as undeletable.
    """
    query = update.callback_query
    if query is None or query.inline_message_id is not None or query.message is None:
        return False
    return dt.datetime.now(dt.UTC) - query.message.date < MESSAGE_DELETION_WINDOW


def ambient_update_id() -> int | None:
    """The update this invocation runs under, bound once by the handler entry point.

    Anything the bot does outside an update — a recurrent event, a web callback, a CLI job — has
    none, and a refresh queued from there simply carries no origin.
    """
    update_id = structlog.contextvars.get_contextvars().get("update_id")
    return update_id if isinstance(update_id, int) else None


class TelegramApiWrapper(Protocol):
    # The process's card-refresh queue, attached where the api is built for a handler and left
    # None everywhere else — a CLI job, a recurrent event, and the worker's own api, which is what
    # keeps a background job from handing its fan-out back to the queue running it.
    refresh_queue: RefreshQueue | None

    @property
    def adapter(self) -> ContextOrBotAdapter: ...
    @adapter.setter
    def adapter(self, adapter: ContextOrBotAdapter): ...
    @property
    def immediate(self) -> TelegramApiWrapper: ...
    # The capture lifecycle, driven by db.begin_write (directly or via with_session(write=True)).
    def begin_capture(self) -> ApiOutbox: ...
    def end_capture(self): ...
    async def execute_queued(self, outbox: ApiOutbox): ...
    async def send_message(
        self,
        update: Update,
        view: MitupView | RichContent | str,
        *,
        strategy: OutboxStrategy | None = None,
    ) -> Message | None: ...
    async def send_rich_payload(self, chat_id: int, message: RichMessagePayload) -> Message | None: ...
    async def send_draft(self, update: Update, view: MitupView | RichContent | str, *, draft_id: int): ...
    async def send_message_to_user(self, user: User, view: MitupView | RichContent | str) -> Message | None: ...
    async def send_message_to_chat(self, chat_id: int, view: MitupView | RichContent | str) -> Message | None: ...
    async def send_messages_to_users(
        self,
        users: Sequence[User],
        views: Sequence[MitupView | RichContent | str],
        on_success: Sequence[Callable[[User], None]] | None = None,
        on_error: Sequence[Callable[[User, Exception], None]] | None = None,
        on_unreachable: Sequence[Callable[[User], None]] | None = None,
    ): ...
    async def edit_message(self, update: Update, view: MitupView | RichContent | str) -> Message | bool: ...
    async def delete_message(self, update: Update) -> bool: ...
    async def edit_message_for_user(
        self, user: User, message_id: int, view: MitupView | RichContent | str
    ) -> Message | bool: ...
    async def answer_inline_query(
        self,
        update: Update,
        results: list[MitupInlineView],
        button: InlineResultsButton | None = None,
        cache_time: int = 60,
    ): ...
    async def answer_callback_query(
        self,
        update: Update,
        text: str | FormattedText | None = None,
        show_alert: bool = False,
        *,
        url: str | None = None,
    ): ...
    async def close_callback_query(self, update: Update): ...
    async def update_single_meeting_message(
        self,
        message: MessageModel,
        meeting: Meetup,
        was_deleted: bool = False,
        has_finished: bool = False,
    ): ...
    async def update_meeting_messages(
        self,
        *,
        meeting: Meetup,
        current_message: MessageModel | None = None,
        skip_current: bool = False,
        was_deleted: bool = False,
        has_finished: bool = False,
        only_message_db_ids: frozenset[int] | None = None,
        strategy: OutboxStrategy | None = None,
    ): ...
    async def notify_users_promoted_from_waiting_list(
        self,
        joined_users: Sequence[JoinedUsers],
        meeting: Meetup,
    ): ...
    # Immediate membership operations on a group or channel, never routed through the outbox. Each
    # answers whether Telegram applied the change, so a caller never records a membership move that
    # a swallowed Forbidden/BadRequest prevented.
    async def leave_chat(self, chat_id: int) -> bool: ...
    async def approve_chat_join_request(self, chat_id: int, tg_user_id: int) -> bool: ...
    async def decline_chat_join_request(self, chat_id: int, tg_user_id: int) -> bool: ...
    async def ban_chat_member(self, chat_id: int, tg_user_id: int) -> bool: ...
    async def unban_chat_member(self, chat_id: int, tg_user_id: int, only_if_banned: bool = True) -> bool: ...
    async def is_chat_member(self, chat_id: int, tg_user_id: int) -> bool: ...
    async def is_chat_admin(self, chat_id: int, tg_user_id: int) -> bool: ...
    async def is_chat_banned(self, chat_id: int, tg_user_id: int) -> bool: ...


async def replace_message(api: TelegramApiWrapper, update: Update, view: MitupView | RichContent | str):
    """Put *view* in the chat in place of the tapped message.

    Every client plays a dissolve animation on a message the bot removes, so the screen the tap
    acted on is seen going away, and *view* follows from the background worker once the animation
    has run, off the request that answered the tap. Past the deletion window there is nothing to
    dissolve and *view* is edited over it instead.
    """
    if not message_is_deletable(update):
        await api.edit_message(update=update, view=view)
        return
    await api.delete_message(update=update)
    chat_id = get_update_guards().chat(update).id
    await api.send_message(update=update, view=view, strategy=screen_replacement_strategy(chat_id))


class _ImmediateApi:
    """Escape hatch for the rare call that must run before commit (`context.api.immediate.X(...)`).

    Temporarily lifts the capture mode of the wrapped api so the call executes right away,
    inside the open transaction — meaning its failure aborts the transaction. Keep usages
    rare and greppable; the default under write-mode handlers is the post-commit queue.
    """

    def __init__(self, api: TelegramApi):
        self._api = api

    def __getattr__(self, name: str):
        attribute = getattr(self._api, name)
        if not callable(attribute):
            return attribute

        async def run_immediately(*args, **kwargs):
            outbox, self._api._outbox = self._api._outbox, None
            try:
                return await attribute(*args, **kwargs)
            finally:
                self._api._outbox = outbox

        return run_immediately


class TelegramApi:
    # Class-level default so subclasses that skip __init__ (the test MockApi) still start
    # in immediate mode.
    _outbox: ApiOutbox | None = None
    # Attached at construction by whoever builds an api for a handler; see the protocol.
    refresh_queue: RefreshQueue | None = None
    # The tap Telegram last took an answer to, or last refused as too old. Another answer to it would
    # never reach the user.
    _closed_query_id: str | None = None

    def __init__(self):
        self._adapter: ContextOrBotAdapter | None = None
        self._outbox = None

    @property
    def adapter(self) -> ContextOrBotAdapter:
        if self._adapter is None:
            raise ValueError("Adapter not set")
        return self._adapter

    @adapter.setter
    def adapter(self, adapter: ContextOrBotAdapter):
        self._adapter = adapter

    @property
    def immediate(self) -> TelegramApiWrapper:
        return cast(TelegramApiWrapper, _ImmediateApi(self))

    # -- Outbox lifecycle -------------------------------------------------------------------
    # Driven exclusively by db.begin_write (directly or via with_session(write=True)):
    # capture between begin_capture and end_capture, then execute_queued after the
    # transaction committed.

    def begin_capture(self) -> ApiOutbox:
        """Switch the api into capture mode: subsequent calls enqueue instead of executing."""
        if self._outbox is not None:
            raise RuntimeError("Api capture already active; write-mode handlers cannot nest")
        self._outbox = ApiOutbox()
        return self._outbox

    def end_capture(self):
        self._outbox = None

    async def execute_queued(self, outbox: ApiOutbox):
        """Drain the queued calls, then submit the fan-outs `defer_meeting_refresh` recorded.

        This is the after-commit end of that hand-off, which is the only point a job may be
        submitted from: it re-reads the meeting, so it must not start against a transaction still
        open. The submission also sits outside the drain because an outbox can carry a refresh and
        no calls at all — every card the invocation rendered may have matched what Telegram already
        shows — and that refresh still has to reach the queue. A queue at its cap or already
        stopping refuses one and records the drop; the cards then keep what they show until the
        meeting changes again.
        """
        await self._drain_outbox(outbox)
        if self.refresh_queue is None:
            return
        for refresh in outbox.meeting_refreshes:
            self.refresh_queue.submit(refresh)

    async def _drain_outbox(self, outbox: ApiOutbox):
        """Execute the queued calls in order, after the handler's transaction committed.

        The action the user took has already landed, so nothing here is reported back to them:
        every call is attempted, its failure recorded, and the drain never raises. Two bounds apply:
        ``DRAIN_NETWORK_FAILURE_LIMIT`` consecutive network failures abandon the rest of the queue,
        and ``DRAIN_INLINE_EDIT_TIMEOUT_LIMIT`` slow inline edits skip the inline edits still queued.
        """
        if not outbox.calls:
            return
        report = DrainReport(queued=len(outbox.calls))
        for index, queued in enumerate(outbox.calls):
            if queued.inline_message_id is not None and report.inline_edits_are_stalled:
                report.skipped_inline_message_ids.append(queued.inline_message_id)
                continue
            report.record(await self._drain_queued_call(queued, outbox))
            if report.network_is_dead:
                report.abandoned = [call.name for call in outbox.calls[index + 1 :]]
                log.error(
                    "Post-commit drain abandoned: Telegram unreachable",
                    consecutive_network_failures=report.consecutive_network_failures,
                    abandoned_calls=report.abandoned,
                )
                break
        if report.skipped_inline_message_ids:
            log.warning(
                "Post-commit drain skipped inline edits",
                skipped_inline_message_ids=report.skipped_inline_message_ids,
                inline_edit_timeouts=report.inline_edit_timeouts,
                reason="inline_edit_timeout_limit",
            )
        log.info(
            "Post-commit drain finished",
            queued=report.queued,
            sent=report.sent,
            failed=report.failed,
            abandoned=len(report.abandoned),
            skipped_inline_edits=len(report.skipped_inline_message_ids),
            inline_edit_timeouts=report.inline_edit_timeouts,
        )

    async def _drain_queued_call(self, queued: QueuedApiCall, outbox: ApiOutbox) -> DrainOutcome:
        """Execute one queued call and classify how it ended, never raising: a rendering failure
        after commit is not the user's problem, and the calls behind this one are independent
        deliveries to other chats."""
        try:
            await invoke_with_network_retry(queued.name, queued.invoke, queued.idempotent)
        except InactiveUserInteraction as exc:
            # The write lifecycle's reconcile transaction marks the user inactive.
            outbox.inactive_tg_user_ids.append(exc.tg_user_id)
            log.info("User unreachable during post-commit fan-out", tg_user_id=exc.tg_user_id)
        except BadRequest as exc:
            if any(pattern.findall(exc.message) for pattern in EDIT_MESSAGE_ERRORS_TO_IGNORE_PATTERNS):
                return DrainOutcome.SENT
            self._record_queued_failure(queued, exc)
            return DrainOutcome.FAILED
        except NetworkError as exc:
            self._record_queued_failure(queued, exc)
            return network_failure_outcome(queued, exc)
        except Exception as exc:
            self._record_queued_failure(queued, exc)
            return DrainOutcome.FAILED
        return DrainOutcome.SENT

    def _record_queued_failure(self, queued: QueuedApiCall, exc: Exception):
        log_telegram_failure("Queued Telegram call failed after commit", exc, queued.payload, queued_call=queued.name)
        # The aggregate `Fault` belongs to the invocation, which is still on its way to completing
        # normally — emitting it here would append a second value to the same EMF datapoint. The
        # per-failure detail rides on the log line above, where a drain with several failures keeps
        # every one of them; EMF properties are scalar and last-writer-wins on the shared logger.
        self.adapter.emit_metric(MetricKey.POST_COMMIT_API_FAULT)

    def _enqueue(
        self,
        name: str,
        invoke: Callable[[], Coroutine[Any, Any, object]],
        payload: dict[str, Any] | None = None,
        idempotent: bool = False,
        inline_message_id: str | None = None,
    ):
        assert self._outbox is not None
        self._outbox.calls.append(QueuedApiCall(name, invoke, payload or {}, idempotent, inline_message_id))

    async def _call_or_enqueue[T](
        self,
        name: str,
        invoke: Callable[[], Coroutine[Any, Any, T]],
        default_result: T,
        payload: dict[str, Any] | None = None,
        idempotent: bool = False,
        inline_message_id: str | None = None,
    ) -> T:
        """Shared mode branch for the public api methods: execute ``invoke`` immediately, or
        under capture enqueue it and return ``default_result``. Callers prepare ``invoke``
        beforehand so validation and view rendering always happen at enqueue time; ``payload``
        is the loggable snapshot of what the call sends, reported when it fails. ``idempotent``
        decides whether a network failure is retried in either mode, and ``inline_message_id``
        tells the post-commit drain how to count one."""
        if self._outbox is not None:
            self._enqueue(name, invoke, payload, idempotent, inline_message_id)
            return default_result
        return await self._invoke_logging_failure(name, invoke, payload, idempotent)

    async def _invoke_logging_failure[T](
        self,
        name: str,
        invoke: Callable[[], Coroutine[Any, Any, T]],
        payload: dict[str, Any] | None,
        idempotent: bool,
    ) -> T:
        """Await the call with the network retry, logging its payload once the last attempt failed so
        a raised Telegram error always shows what it tried to send. ``InactiveUserInteraction`` stays
        silent here: it is an expected business signal already logged at its raise site."""
        try:
            return await invoke_with_network_retry(name, invoke, idempotent)
        except InactiveUserInteraction:
            raise
        except Exception as error:
            log_telegram_failure("Telegram call failed", error, payload or {}, telegram_call=name)
            raise

    # -- Public api -------------------------------------------------------------------------

    async def send_message(
        self,
        update: Update,
        view: MitupView | RichContent | str,
        *,
        strategy: OutboxStrategy | None = None,
    ) -> Message | None:
        """Send *view* to the chat *update* came from.

        With a *strategy*, the rendered message is handed to the background worker under the
        strategy's key instead of being sent here, so a burst of updates leaves one message in
        the chat. Without a background queue the message is sent as usual.
        """
        chat_id = get_update_guards().chat(update).id
        resolved = resolve_view(view, "send_message")
        payload = {"chat_id": chat_id} | view_log_payload(resolved)
        if strategy is not None and self._outbox is not None and self.refresh_queue is not None:
            send = KeyedSend(
                key=strategy.key,
                chat_id=chat_id,
                payload=resolved.rich_message(),
                origin_update_id=ambient_update_id(),
                hold_seconds=strategy.hold_seconds,
            )
            self._enqueue("submit_keyed_send", partial(self.submit_keyed_send, send), payload)
            return None
        return await self._call_or_enqueue("send_message", partial(self._send_now, chat_id, resolved), None, payload)

    async def send_draft(self, update: Update, view: MitupView | RichContent | str, *, draft_id: int):
        """Show *view* right away as a draft in the chat *update* came from.

        A draft is a preview Telegram removes on its own when the bot sends its next message, so it
        is sent at once rather than after commit, and a failure is only logged: the real answer
        follows either way.
        """
        chat_id = get_update_guards().chat(update).id
        payload = resolve_view(view, "send_draft").rich_message()
        try:
            await self.adapter.bot.do_api_request(
                SEND_RICH_MESSAGE_DRAFT_ENDPOINT,
                api_kwargs={"chat_id": chat_id, "draft_id": draft_id, "rich_message": payload.to_api_dict()},
            )
        except TelegramError:
            log.warning("Draft message not shown", chat_id=chat_id, draft_id=draft_id, exc_info=True)

    async def submit_keyed_send(self, send: KeyedSend):
        """Submit *send* to the background worker. Runs from the outbox, after the transaction that
        rendered the message has committed."""
        assert self.refresh_queue is not None, "send_message only enqueues this when a queue exists"
        self.refresh_queue.submit(send)

    async def _send_now(self, chat_id: int, view: MitupView) -> Message | None:
        """Send *view* to *chat_id*, re-rendering it without its custom emoji if Telegram rejects
        them. The view renders itself per attempt, so the retry sends the stripped body rather than
        the one that was refused."""
        return await retry_without_custom_emoji(
            lambda without_custom_emoji: self._send_rich_message_now(
                chat_id, view.rich_message(without_custom_emoji=without_custom_emoji)
            ),
            view.carries_custom_emoji,
        )

    async def _send_rich_message_now(self, chat_id: int, message: RichMessagePayload) -> Message | None:
        """Post *message* to *chat_id*, uploading the file it carries beside it. There is no
        link-preview parameter: what a rich message previews is governed by its own content."""
        message.check_length()
        return await self.adapter.bot.do_api_request(
            SEND_RICH_MESSAGE_ENDPOINT,
            api_kwargs={"chat_id": chat_id, "rich_message": message.to_api_dict()} | message.upload_kwargs(),
            return_type=Message,
        )

    async def send_rich_payload(self, chat_id: int, message: RichMessagePayload) -> Message | None:
        """Send an already rendered *message* to *chat_id*. If Telegram rejects its custom emoji,
        send it again with the custom emoji replaced by plain emoji."""
        return await retry_without_custom_emoji(
            lambda without_custom_emoji: self._send_rich_message_now(
                chat_id,
                replace(message, html=without_custom_emoji_markup(message.html)) if without_custom_emoji else message,
            ),
            carries_custom_emoji_markup(message.html),
        )

    async def send_message_to_user(self, user: User, view: MitupView | RichContent | str) -> Message | None:
        resolved = resolve_view(view, "send_message_to_user")
        return await self._call_or_enqueue(
            "send_message_to_user",
            partial(self._send_user_message_now, user.tg_user_id, resolved),
            None,
            {"chat_id": user.tg_user_id} | view_log_payload(resolved),
        )

    async def send_message_to_chat(self, chat_id: int, view: MitupView | RichContent | str) -> Message | None:
        """Send *view* to *chat_id* with no update in hand. The recipient is a group or channel the
        bot is in, so a refusal is an ordinary Telegram error rather than an inactive user."""
        resolved = resolve_view(view, "send_message_to_chat")
        return await self._call_or_enqueue(
            "send_message_to_chat",
            partial(self._send_now, chat_id, resolved),
            None,
            {"chat_id": chat_id} | view_log_payload(resolved),
        )

    async def _send_user_message_now(self, tg_user_id: int, view: MitupView) -> Message | None:
        try:
            return await self._send_now(tg_user_id, view)
        except (Forbidden, BadRequest) as e:
            if (reason := unreachable_caller_reason(e)) is None:
                raise
            log.warning(PRIVATE_MESSAGE_REFUSED_EVENT, tg_user_id=tg_user_id, reason=reason.value)
            raise InactiveUserInteraction(tg_user_id, private=True, reason=reason) from e

    async def send_messages_to_users(
        self,
        users: Sequence[User],
        views: Sequence[MitupView | RichContent | str],
        on_success: Sequence[Callable[[User], None]] | None = None,
        on_error: Sequence[Callable[[User, Exception], None]] | None = None,
        on_unreachable: Sequence[Callable[[User], None]] | None = None,
    ):
        """Send one view per user, classifying every user by how their send resolved.

        Exactly one callback runs per user: `on_success` when the message reached them,
        `on_unreachable` when they have blocked the bot or no longer exist, `on_error` for any
        other failure. An unreachable user is also marked inactive in the database and raises
        nothing, so a batch never fails on one blocked recipient; under capture mode the marking
        happens in the decorator's reconcile transaction instead of inline.
        """

        if len(users) != len(views):
            raise ValueError("The number of users and views must be the same")

        if self._outbox is not None:
            self._enqueue_user_messages(users, views, has_callbacks=bool(on_success or on_error or on_unreachable))
            return

        results = await gather(
            *(self.send_message_to_user(user=user, view=view) for user, view in zip(users, views, strict=True)),
            return_exceptions=True,
        )

        for index, (user, result) in enumerate(zip(users, results, strict=True)):
            if isinstance(result, InactiveUserInteraction):
                self._mark_user_inactive(user)
                if on_unreachable:
                    on_unreachable[index](user)
            elif isinstance(result, Exception):
                log.exception("Error sending message to user", user_id=user.id, exc_info=result)
                if on_error:
                    on_error[index](user, result)
            elif on_success:
                on_success[index](user)

    def _enqueue_user_messages(
        self,
        users: Sequence[User],
        views: Sequence[MitupView | RichContent | str],
        *,
        has_callbacks: bool,
    ):
        if has_callbacks:
            # The callbacks run against live ORM objects; after commit their effects would
            # be silently lost. Callers that need them must opt into pre-commit execution.
            raise ValueError("Result callbacks cannot run after commit; use context.api.immediate instead")
        for user, view in zip(users, views, strict=True):
            resolved = resolve_view(view, "send_messages_to_users")
            self._enqueue(
                "send_messages_to_users",
                partial(self._send_user_message_now, user.tg_user_id, resolved),
                {"chat_id": user.tg_user_id} | view_log_payload(resolved),
            )

    def _mark_user_inactive(self, user: User):
        user.mark_inactive(InactiveReason.FANOUT_UNREACHABLE)

    async def notify_users_promoted_from_waiting_list(
        self,
        joined_users: Sequence[JoinedUsers],
        meeting: Meetup,
    ):
        users = [link.user for link in joined_users if link.invited_by is None]
        views_to_send = [
            MeetingJoinMessages.PROMOTED_FROM_WAITING_LIST.rich(lang=user.lang, meeting_title=title_content(meeting))
            for user in users
        ]
        await self.send_messages_to_users(
            users=users,
            views=views_to_send,
        )

    async def edit_message(self, update: Update, view: MitupView | RichContent | str) -> Message | bool:
        resolved = resolve_view(view, "edit_message")
        target = edit_target(update)
        return await self._call_or_enqueue(
            "edit_message",
            partial(self._edit_message_now, target, resolved),
            cast("Message | bool", False),
            edit_target_log_payload(target) | view_log_payload(resolved),
            idempotent=True,
            inline_message_id=target[2],
        )

    async def _edit_rich_text_now(self, target: EditTarget, message: RichMessagePayload) -> Message | bool:
        """Telegram accepts a direct file upload on a chat-message edit and rejects one on an
        inline-message edit."""
        message.check_length()
        return await self.adapter.bot.do_api_request(
            EDIT_MESSAGE_TEXT_ENDPOINT,
            api_kwargs=edit_target_api_kwargs(target)
            | {"rich_message": message.to_api_dict()}
            | message.markup_kwargs()
            | message.upload_kwargs(),
            return_type=Message,
        )

    async def _edit_message_now(self, target: EditTarget, view: MitupView) -> Message | bool:
        # An inline-addressed message keeps its buttons as a classic keyboard (see
        # `classic_markup`), and an edit that folded them into the content instead would strip
        # that keyboard off the card.
        inline_addressed = target[2] is not None
        async with handle_edit_errors(adapter=self.adapter):
            return await retry_without_custom_emoji(
                lambda without_custom_emoji: self._edit_rich_text_now(
                    target,
                    view.rich_message(without_custom_emoji=without_custom_emoji, inline_addressed=inline_addressed),
                ),
                view.carries_custom_emoji,
            )
        return False

    async def delete_message(self, update: Update) -> bool:
        """Remove the message *update* was tapped on, answering whether Telegram took it."""
        chat_id, message_id, _ = edit_target(update)
        if chat_id is None or message_id is None:
            raise NoMessageAvailable("Cannot delete message, it is addressed by inline_message_id")
        return await self._call_or_enqueue(
            "delete_message",
            partial(self._delete_message_now, chat_id, message_id),
            False,
            {"chat_id": chat_id, "message_id": message_id},
            idempotent=True,
        )

    async def _delete_message_now(self, chat_id: int, message_id: int) -> bool:
        try:
            return await self.adapter.bot.delete_message(chat_id, message_id)
        except BadRequest as error:
            if not any(pattern.findall(error.message) for pattern in MESSAGE_NOT_DELETED_ERROR_PATTERNS):
                raise
            log.info("Message to delete stays in the chat", reason="message_not_deleted", chat_id=chat_id)
            return False

    async def edit_message_for_user(
        self, user: User, message_id: int, view: MitupView | RichContent | str
    ) -> Message | bool:
        """Edit a message in a user's private chat by explicit ``message_id``, without an ``Update``.

        The private-chat id equals the user's ``tg_user_id``, so the edit target is derived from the
        user rather than an incoming update — this is the edit counterpart of ``send_message_to_user``
        for out-of-band callers (e.g. the Patreon OAuth web callback refreshing the tapped Collaborate
        message). Routes through the same ``_edit_message_now`` suppression as update-based edits.
        """
        resolved = resolve_view(view, "edit_message_for_user")
        target: EditTarget = (user.tg_user_id, message_id, None)
        return await self._call_or_enqueue(
            "edit_message_for_user",
            partial(self._edit_message_now, target, resolved),
            cast("Message | bool", False),
            edit_target_log_payload(target) | view_log_payload(resolved),
            idempotent=True,
        )

    async def answer_inline_query(
        self,
        update: Update,
        results: list[MitupInlineView],
        button: InlineResultsButton | None = None,
        cache_time: int = 60,
    ):
        query = get_update_guards().valid_inline_query(update)
        # Rendered at enqueue time so the queued call carries only plain data under capture.
        inline_results = [view.inline_result() for view in results]
        results_button = (
            InlineQueryResultsButton(text=button.text, start_parameter=button.start_parameter).to_dict()
            if button
            else None
        )
        await self._call_or_enqueue(
            "answer_inline_query",
            partial(self._answer_inline_query_now, query.id, inline_results, results_button, cache_time),
            None,
            {"query_id": query.id, "query_len": len(query.query), "result_count": len(inline_results)},
            idempotent=True,
        )

    async def _answer_inline_query_now(
        self,
        query_id: str,
        inline_results: list[dict[str, Any]],
        results_button: dict[str, Any] | None,
        cache_time: int,
    ):
        """Answer the query with results whose picked message is a rich one.

        The results go out raw because PTB's `InlineQueryResult` types model no rich content; each
        one already carries its whole message, buttons included, so none attaches a `reply_markup`.
        """
        api_kwargs: dict[str, Any] = {
            "inline_query_id": query_id,
            "results": inline_results,
            "cache_time": cache_time,
        }
        if results_button is not None:
            api_kwargs["button"] = results_button
        if await self.adapter.bot.do_api_request(ANSWER_INLINE_QUERY_ENDPOINT, api_kwargs=api_kwargs):
            return
        raise AnswerInlineQueryError(query_id)

    async def answer_callback_query(
        self,
        update: Update,
        text: str | FormattedText | None = None,
        show_alert: bool = False,
        *,
        url: str | None = None,
    ):
        """Acknowledge a tap, unless Telegram already took an answer to it. A tap too old to answer is
        logged and raises nothing.

        Telegram opens a `url` from any bot only for a `t.me/<bot>?start=` link, and the url is never
        logged: it can carry a signed token.
        """
        if isinstance(text, FormattedText) and text.entities:
            raise ValueError("Callback query text should not contain entities")

        _text = text.text if isinstance(text, FormattedText) else text

        if _text is not None and len(_text) > CALLBACK_QUERY_TEXT_LIMIT:
            raise CallbackQueryTextTooLong(_text)
        query = get_update_guards().valid_callback_query(update)
        await self._call_or_enqueue(
            "answer_callback_query",
            partial(self._answer_callback_query_now, query.id, _text, show_alert, url),
            None,
            {"query_id": query.id, "text_len": len(_text or ""), "show_alert": show_alert},
            idempotent=True,
        )

    async def _answer_callback_query_now(self, query_id: str, text: str | None, show_alert: bool, url: str | None):
        if query_id == self._closed_query_id:
            log.info("Callback query answer skipped", reason="tap_already_closed")
            return
        try:
            await self.adapter.bot.answer_callback_query(query_id, text=text, show_alert=show_alert, url=url)
        except BadRequest as error:
            if not QUERY_TOO_OLD_ERROR_PATTERN.search(error.message):
                raise
            log.warning("Callback query answer refused", reason="callback_query_too_old")
        self._closed_query_id = query_id

    async def close_callback_query(self, update: Update):
        """Give a tap nobody answered an empty answer, so its button stops loading.

        Sent once and never queued, so call it after the handler's own answer was sent. A Telegram
        failure raises nothing.
        """
        query_id = get_update_guards().valid_callback_query(update).id
        if query_id == self._closed_query_id:
            return
        with suppress(TelegramError):
            await self._answer_callback_query_now(query_id, text=None, show_alert=False, url=None)

    def _render_meeting_message_edit(
        self,
        message: MessageModel,
        meeting: Meetup,
        was_deleted: bool,
        has_finished: bool,
    ) -> MeetingMessageEdit:
        """Render one stored meeting message into a plain edit payload.

        A meeting that was deleted or has finished renders with no buttons at all. A deleted one
        carries nothing of the meeting but its language: no photos, and no row id, since the row
        goes with the meeting.
        """
        if was_deleted:
            return MeetingMessageEdit(
                message_db_id=None,
                chat_id=message.chat_id,
                message_id=message.message_id,
                inline_message_id=message.inline_message_id,
                content=MeetingDisplayMessages.DELETED_BANNER.rich(lang=meeting.lang),
                keyboard=None,
            )

        view = (
            meeting_views.inline_view(meeting, chat_instance=message.chat_instance)
            if message.inline_message_id or message.chat_id != meeting.owner.tg_user_id
            else meeting_views.owner_view(meeting)
        )

        # Update the stored buttons to match the current view to ensure they are persisted.
        # The mutation is tracked by MutableModel and lands with the surrounding transaction's
        # flush/commit — the message is either already persistent or pending via the meeting's
        # messages cascade, so no explicit session.add is needed.
        # TODO: We might want to remove the persistency on this message. Not sure what was the
        # reason to have it to begin with
        message.buttons.keyboard = view.menu

        # Determine the text, entities and buttons based on meeting state
        if has_finished:
            # The owner's card is built out of controls, so a finished meeting renders from the
            # shared body instead.
            body = meeting_views.shared_body(meeting, finished=True)
            keyboard = None
        else:
            body = view.message
            keyboard = view.menu

        return MeetingMessageEdit(
            message_db_id=message.id,
            chat_id=message.chat_id,
            message_id=message.message_id,
            inline_message_id=message.inline_message_id,
            content=body,
            keyboard=keyboard,
            photos=meeting_views.meeting_photos(meeting),
        )

    async def _edit_meeting_message_now(self, edit: MeetingMessageEdit) -> bool:
        """Execute a rendered meeting-message edit. Returns True when Telegram reports the
        message unreachable (deleted by the user, or its chat gone), leaving the DB cleanup
        to the caller."""
        target: EditTarget = (edit.chat_id, edit.message_id, edit.inline_message_id)
        try:
            await retry_without_custom_emoji(
                lambda without_custom_emoji: self._edit_rich_text_now(
                    target, edit.rich_message(without_custom_emoji=without_custom_emoji)
                ),
                edit.carries_custom_emoji,
            )
        except BadRequest as e:
            # Sometimes the message does not need to be updated but we don't know that in
            # advance — ignore the error when it happens
            if any(pattern.findall(e.message) for pattern in EDIT_MESSAGE_ERRORS_TO_IGNORE_PATTERNS):
                return False
            if any(pattern.findall(e.message) for pattern in MESSAGE_NOT_FOUND_ERROR_PATTERNS):
                log.info(
                    "Meeting message unreachable, dropping it",
                    chat_id=edit.chat_id,
                    reason="message_not_found",
                )
                return True
            raise
        except Forbidden as e:
            # The chat can no longer be written to (the user blocked the bot, deactivated
            # their account, or the bot lost access to the group): the stored message can
            # never be edited again, so it gets the same dead-message treatment.
            log.warning(
                "Meeting message unreachable, dropping it",
                chat_id=edit.chat_id,
                reason="chat_forbidden",
                error=str(e),
            )
            return True
        return False

    async def _queued_meeting_message_edit(self, edit: MeetingMessageEdit, outbox: ApiOutbox):
        """Run one queued card edit and record what the reconcile transaction should write: the
        row to drop when Telegram reported the card gone, otherwise the digest it just confirmed.

        A failure records neither, on purpose. The stored digest then still describes what is on
        Telegram, so the next render of that card mismatches and repairs it.
        """
        unreachable = await self._edit_meeting_message_now(edit)
        if edit.message_db_id is None:
            return
        if unreachable:
            outbox.dead_message_ids.append(edit.message_db_id)
            return
        # Both a plain success and the swallowed "message is not modified" land here: either way
        # the content is on Telegram.
        outbox.confirmed_render_digests[edit.message_db_id] = edit.digest

    async def update_single_meeting_message(
        self,
        message: MessageModel,
        meeting: Meetup,
        was_deleted: bool = False,
        has_finished: bool = False,
    ):
        """
        Updates a single meeting message with the current meeting view.

        The view renders at call time; under capture the plain payload is queued and a
        user-deleted message is recorded for the write lifecycle's reconcile transaction,
        which owns the dead-row cleanup for every caller. In immediate mode a dead message
        only emits its metric — the stale row is picked up by the next write-mode fan-out.

        A capture-mode render whose digest matches the one Telegram last confirmed for the card
        queues nothing: the edit would be answered "message is not modified" and that round trip
        counts against the bot-wide flood limit. Immediate mode edits unconditionally.
        """
        edit = self._render_meeting_message_edit(message, meeting, was_deleted, has_finished)
        payload = meeting_edit_log_facts(edit)
        if self._outbox is not None:
            if edit.digest != message.render_digest:
                self._enqueue(
                    "update_meeting_message",
                    partial(self._queued_meeting_message_edit, edit, self._outbox),
                    payload,
                    idempotent=True,
                    inline_message_id=edit.inline_message_id,
                )
            else:
                log.info(
                    "Meeting card edit skipped",
                    message_db_id=message.id,
                    reason="digest_unchanged",
                )
            return
        await self._invoke_logging_failure(
            "update_meeting_message",
            partial(self._edit_meeting_message_now, edit),
            payload,
            idempotent=True,
        )

    def defer_meeting_refresh(
        self,
        meeting: Meetup,
        current_message: MessageModel | None,
        message_db_ids: frozenset[int] | None = None,
        strategy: OutboxStrategy | None = None,
    ) -> bool:
        """Record a refresh of *meeting* on the outbox instead of drawing the rest of its cards
        here, answering whether it was recorded.

        Recording is all that happens inside the transaction; `execute_queued` submits the refresh
        to the queue once that transaction has committed, because the job re-reads the meeting.
        Only a capture-mode fan-out can defer, since the outbox is what carries it across that
        boundary. *message_db_ids* is the set of cards the job covers, None meaning every card.
        *strategy* gives the hold the job waits before drawing them.
        """
        queue = self.refresh_queue
        if self._outbox is None or queue is None or not queue.accepts_fanout or meeting.id is None:
            return False
        self._outbox.meeting_refreshes.append(
            MeetingRefresh(
                meeting_id=meeting.id,
                skip_message_db_id=current_message.id if current_message is not None else None,
                message_db_ids=message_db_ids,
                origin_update_id=ambient_update_id(),
                hold_seconds=0.0 if strategy is None else strategy.hold_seconds,
            )
        )
        return True

    async def update_meeting_messages(
        self,
        *,
        meeting: Meetup,
        current_message: MessageModel | None = None,
        skip_current: bool = False,
        was_deleted: bool = False,
        has_finished: bool = False,
        only_message_db_ids: frozenset[int] | None = None,
        strategy: OutboxStrategy | None = None,
    ):
        """
        Updates all tracked messages for a meeting, `current_message` first for immediate
        feedback (`skip_current` when the caller already handles it separately).

        `only_message_db_ids` narrows the cards behind the current one to the ones the caller knows
        its change can reach, None meaning every card. The scope rides the deferral, so a job draws
        the same set whenever the worker gets to it, and a scope that matches no card ends the
        fan-out here rather than queueing a job with nothing to draw.

        Every card behind the current one goes to the background worker where a queue accepts it,
        so the invocation ends once the card the user is looking at is drawn. A deletion or a
        finish is the exception and always draws every card here: both render rows that die in the
        same transaction, so a job reading the meeting afterwards would find nothing to draw.

        *strategy* gives the hold the deferred job waits, so a burst of changes to one meeting
        draws its cards once.
        """
        terminal = was_deleted or has_finished
        assert not (terminal and only_message_db_ids is not None), "A deletion or a finish draws every card"
        assert strategy is None or strategy.key == meeting_job_key(meeting.db_id), (
            "A fan-out strategy must be keyed by the meeting being drawn"
        )
        # First lets update the current message for a better user experience
        if current_message and not skip_current:
            await self.update_single_meeting_message(
                current_message,
                meeting,
                was_deleted=was_deleted,
                has_finished=has_finished,
            )
        editable = [
            message
            for message in meeting.messages
            if message != current_message and (only_message_db_ids is None or message.id in only_message_db_ids)
        ]
        if not editable:
            return
        if not terminal and self.defer_meeting_refresh(meeting, current_message, only_message_db_ids, strategy):
            return
        for message in editable:
            await self.update_single_meeting_message(
                message,
                meeting,
                was_deleted=was_deleted,
                has_finished=has_finished,
            )

    # -- Chat membership operations ----------------------------------------------------------
    # Immediate ops (never enqueued): leaving a chat, join-request gating and ban/unban for the
    # hosts-only group. A Telegram failure is logged and swallowed so it never crashes the caller
    # (the join-request handler, the daily supporter-check job, or the Collaborate screen render),
    # and reported as False so the caller records what it actually achieved rather than
    # announcing a membership change Telegram refused. The round-trip itself is recorded by the
    # outbound instrumentation, so only the swallowed refusal is logged here.

    async def leave_chat(self, chat_id: int) -> bool:
        try:
            await self.adapter.bot.leave_chat(chat_id=chat_id)
        except (Forbidden, BadRequest) as e:
            log.warning("Failed to leave chat", chat_id=chat_id, reason=membership_refusal(e), error=str(e))
            return False
        return True

    async def approve_chat_join_request(self, chat_id: int, tg_user_id: int) -> bool:
        try:
            await self.adapter.bot.approve_chat_join_request(chat_id=chat_id, user_id=tg_user_id)
        except (Forbidden, BadRequest) as e:
            log.warning(
                "Failed to approve chat join request",
                chat_id=chat_id,
                tg_user_id=tg_user_id,
                reason=membership_refusal(e),
                error=str(e),
            )
            return False
        return True

    async def decline_chat_join_request(self, chat_id: int, tg_user_id: int) -> bool:
        try:
            await self.adapter.bot.decline_chat_join_request(chat_id=chat_id, user_id=tg_user_id)
        except (Forbidden, BadRequest) as e:
            log.warning(
                "Failed to decline chat join request",
                chat_id=chat_id,
                tg_user_id=tg_user_id,
                reason=membership_refusal(e),
                error=str(e),
            )
            return False
        return True

    async def ban_chat_member(self, chat_id: int, tg_user_id: int) -> bool:
        try:
            await self.adapter.bot.ban_chat_member(chat_id=chat_id, user_id=tg_user_id)
        except (Forbidden, BadRequest) as e:
            log.warning(
                "Failed to ban chat member",
                chat_id=chat_id,
                tg_user_id=tg_user_id,
                reason=membership_refusal(e),
                error=str(e),
            )
            return False
        return True

    async def unban_chat_member(self, chat_id: int, tg_user_id: int, only_if_banned: bool = True) -> bool:
        try:
            await self.adapter.bot.unban_chat_member(chat_id=chat_id, user_id=tg_user_id, only_if_banned=only_if_banned)
        except (Forbidden, BadRequest) as e:
            log.warning(
                "Failed to unban chat member",
                chat_id=chat_id,
                tg_user_id=tg_user_id,
                only_if_banned=only_if_banned,
                reason=membership_refusal(e),
                error=str(e),
            )
            return False
        return True

    async def _fetch_chat_member(self, chat_id: int, tg_user_id: int) -> ChatMember | None:
        try:
            return await self.adapter.bot.get_chat_member(chat_id=chat_id, user_id=tg_user_id)
        except (Forbidden, BadRequest) as e:
            log.warning(
                "Failed to fetch chat member",
                chat_id=chat_id,
                tg_user_id=tg_user_id,
                reason=membership_refusal(e),
                error=str(e),
            )
            return None

    async def is_chat_member(self, chat_id: int, tg_user_id: int) -> bool:
        member = await self._fetch_chat_member(chat_id, tg_user_id)
        return member is not None and chat_member_is_present(member)

    async def is_chat_admin(self, chat_id: int, tg_user_id: int) -> bool:
        member = await self._fetch_chat_member(chat_id, tg_user_id)
        return member is not None and chat_member_is_admin(member)

    async def is_chat_banned(self, chat_id: int, tg_user_id: int) -> bool:
        member = await self._fetch_chat_member(chat_id, tg_user_id)
        return member is not None and chat_member_is_banned(member)
