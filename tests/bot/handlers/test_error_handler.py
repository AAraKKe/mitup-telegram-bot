import asyncio
from collections.abc import Callable
from contextlib import suppress
from unittest import mock

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from structlog.testing import capture_logs
from telegram import (
    CallbackQuery,
    Chat,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberUpdated,
    InaccessibleMessage,
    Update,
)
from telegram import User as TgUser
from telegram.error import BadRequest, Forbidden, TelegramError, TimedOut
from telegram.ext import ApplicationHandlerStop

from mitup_bot import bot_links, db
from mitup_bot.api_wrapper import PRIVATE_MESSAGE_REFUSED_EVENT
from mitup_bot.config import Env
from mitup_bot.custom_context import BOT_CONFIG_KEY, fault_fields_from_update
from mitup_bot.exceptions import (
    CallbackQueryNotSet,
    ContextPropertyNotSetError,
    EffectiveChatNotSet,
    EffectiveMessageNotSet,
    EffectiveUserNotSet,
    GuardError,
    InactiveUserInteraction,
    InlineQueryNotSetError,
    MalformedCallbackData,
    MeetingAccessError,
    MeetingFinishedError,
    MeetingGoneError,
    MeetingInactiveOwnerError,
    MeetingNotOwnedError,
    SharedMeetingDeniedError,
    SharedMeetingError,
    SharedMeetingFinishedError,
    SharedMeetingGoneError,
    UnreachableCallerReason,
    UserNotFound,
    UserPendingDeletion,
)
from mitup_bot.handlers import error_handler
from mitup_bot.handlers.error_handler import HANDLED_OUTCOME, SUPPRESSED_EXCEPTIONS, FaultOutcome
from mitup_bot.handlers.main_menu.enums import MainMenuHandlerId
from mitup_bot.handlers.registry import callback_with_metrics
from mitup_bot.keyboards import ButtonConfig, Keyboard
from mitup_bot.models import User
from mitup_bot.models.users import UserStatus
from mitup_bot.monitoring import MetricKey, MetricsClient
from mitup_bot.translations import TranslationEngine
from mitup_bot.utils import callbacks as cb
from mitup_bot.utils.messages import (
    CommonMessages,
    MeetingDisplayMessages,
    MeetingInviteMessages,
    MessageBase,
    PrivacyMessages,
)
from mitup_bot.utils.rich_message import RichContent
from mitup_bot.views import MitupView, RenderContext, factory
from tests.helpers import (
    MockDbSession,
    StubMitupApp,
    StubMitupContext,
    UpdateRequest,
    build_context,
    create_bot_config,
    create_settings,
    create_user,
)
from tests.helpers.constants import (
    DEFAULT_CHAT_ID,
    DEFAULT_MESSAGE_ID,
    DEFAULT_TEST_DATE,
    DEFAULT_TG_USER_PARAMS,
    DEFAULT_USER_ID,
)
from tests.helpers.fixtures import create_update
from tests.helpers.logs import ACCOUNT_NOT_FOUND_LOG_EVENT, ACCOUNT_NOT_FOUND_LOG_REASON
from tests.helpers.monitoring import MetricAssertions


@pytest.mark.parametrize(
    "error, message",
    [(error, message) for error, messages in SUPPRESSED_EXCEPTIONS.items() for message in messages],
)
async def test_errors_ignored(error: type, message: str, context: StubMitupContext, metrics: MetricAssertions):
    error_obj = error(message)

    await error_handler.handler(context, error_obj, Env.DEV)
    await context.metrics.flush()

    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)


async def test_handle_inactive_user_not_found(mock_session: MockDbSession):
    """When no user with that tg_user_id exists, the miss is recorded and nothing transitions."""
    # Do not add any user to the session so the lookup returns None
    with capture_logs() as logs:
        await error_handler.handle_inactive_user(tg_user_id=999)

    missing = next(entry for entry in logs if entry["event"] == "Could not mark an unknown user inactive")
    assert missing["reason"] == "user_row_not_found"
    assert not [entry for entry in logs if entry["event"] == "User status changed"]


async def test_handle_inactive_user_error(
    context: StubMitupContext, user: User, mock_session: MockDbSession, metrics: MetricAssertions
):
    """MEMBER → LEFT transition: the departure MUST be recorded, naming this path."""
    assert user.status is UserStatus.MEMBER

    mock_session.add_object(user, query_field="tg_user_id")

    with capture_logs() as logs:
        await error_handler.handler(
            context,
            InactiveUserInteraction(user.tg_user_id, private=True, reason=UnreachableCallerReason.BOT_BLOCKED_BY_USER),
            Env.DEV,
        )
    await context.metrics.flush()

    assert user.status is UserStatus.LEFT
    changed = next(entry for entry in logs if entry["event"] == "User status changed")
    assert changed["reason"] == "interaction_unreachable"
    assert changed["status"] == "left"
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)


async def test_handle_inactive_user_joined_only_is_noop(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    """JOINED_ONLY users can never be DM-ed, so the error path must NOT transition them or emit the metric.

    Without this guard, every reminder send to a JOINED_ONLY user would mark them LEFT and
    eventually delete them via user_cleanup, defeating the entire purpose of the new enum.
    """
    user = create_user(id=10, tg_user_id=500, status=UserStatus.JOINED_ONLY)
    mock_session.add_object(user, query_field="tg_user_id")

    with capture_logs() as logs:
        await error_handler.handler(
            context,
            InactiveUserInteraction(user.tg_user_id, private=True, reason=UnreachableCallerReason.BOT_BLOCKED_BY_USER),
            Env.DEV,
        )
    await context.metrics.flush()

    assert user.status is UserStatus.JOINED_ONLY
    skipped = next(entry for entry in logs if entry["event"] == "Skipped marking user inactive")
    assert skipped["reason"] == "already_inactive"
    assert not [entry for entry in logs if entry["event"] == "User status changed"]
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)


async def test_handle_inactive_user_left_is_noop(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    """Re-hitting an already-LEFT user must not record a second departure."""
    user = create_user(id=11, tg_user_id=501, status=UserStatus.LEFT)
    mock_session.add_object(user, query_field="tg_user_id")

    with capture_logs() as logs:
        await error_handler.handler(
            context,
            InactiveUserInteraction(user.tg_user_id, private=True, reason=UnreachableCallerReason.BOT_BLOCKED_BY_USER),
            Env.DEV,
        )
    await context.metrics.flush()

    assert user.status is UserStatus.LEFT
    assert not [entry for entry in logs if entry["event"] == "User status changed"]
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)


# --- Answering the tap behind a refused private message ---


@pytest.mark.parametrize(
    "reason, alert",
    [
        (UnreachableCallerReason.BOT_BLOCKED_BY_USER, CommonMessages.BOT_BLOCKED_ALERT.text(lang="es")),
        (
            UnreachableCallerReason.CONVERSATION_NOT_STARTED,
            CommonMessages.CHAT_NOT_STARTED_ALERT.text(lang="es", bot_handle=bot_links.bot_handle()),
        ),
    ],
)
async def test_a_tap_whose_private_reply_is_refused_is_answered_with_why(
    reason: UnreachableCallerReason, alert: str, app: StubMitupApp, mock_session: MockDbSession
):
    """Someone tapping a card in a group may never have opened the bot's chat, and telling them they
    blocked the bot would be false."""
    mock_session.add_user(create_user(id=1, tg_user_id=DEFAULT_USER_ID, settings=create_settings(language="es")))
    context = build_card_context(app, Chat.GROUP)

    outcome = await error_handler.handler(
        context, InactiveUserInteraction(DEFAULT_USER_ID, private=True, reason=reason), Env.PROD
    )

    context.api.assert_answer_callback_query_called(context.telegram_update, text=alert, show_alert=True)
    assert outcome == HANDLED_OUTCOME


async def test_a_refused_message_to_somebody_else_leaves_the_tap_alone(app: StubMitupApp, mock_session: MockDbSession):
    """The refused user can be a meeting owner, whose block says nothing about the person who tapped."""
    owner = create_user(id=2, tg_user_id=DEFAULT_USER_ID + 1)
    mock_session.add_object(owner, query_field="tg_user_id")
    context = build_callback_context(app)

    await error_handler.handler(
        context,
        InactiveUserInteraction(owner.tg_user_id, private=True, reason=UnreachableCallerReason.BOT_BLOCKED_BY_USER),
        Env.PROD,
    )

    context.api.assert_method_just_called("answer_callback_query", times=0)
    assert owner.status is UserStatus.LEFT


async def test_the_refusal_alert_falls_back_to_the_client_language(app: StubMitupApp, mock_session: MockDbSession):
    """Someone who never opened the bot's chat may have no account row to read a language from."""
    context = build_localized_callback_context(app, "es-MX")

    await error_handler.handler(
        context,
        InactiveUserInteraction(DEFAULT_USER_ID, private=True, reason=UnreachableCallerReason.BOT_BLOCKED_BY_USER),
        Env.PROD,
    )

    context.api.assert_answer_callback_query_called(
        context.telegram_update, text=CommonMessages.BOT_BLOCKED_ALERT.text(lang="es_ES"), show_alert=True
    )


async def test_the_refusal_alert_names_the_bot_that_is_running(app: StubMitupApp, mock_session: MockDbSession):
    bot_links.configure("mitupstagingbot")
    context = build_callback_context(app)

    await error_handler.handler(
        context,
        InactiveUserInteraction(DEFAULT_USER_ID, private=True, reason=UnreachableCallerReason.CONVERSATION_NOT_STARTED),
        Env.PROD,
    )

    assert "@mitupstagingbot" in context.api.call_args("answer_callback_query").kwargs["text"]


@pytest.mark.parametrize(
    "error",
    [
        InactiveUserInteraction(DEFAULT_USER_ID, private=True, reason=UnreachableCallerReason.BOT_BLOCKED_BY_USER),
        Forbidden("bot was blocked by the user"),
    ],
    ids=["private_message", "reply_in_the_bot_chat"],
)
async def test_the_tap_is_answered_even_when_the_user_cannot_be_marked_inactive(
    error: Exception, app: StubMitupApp, mock_session: MockDbSession
):
    context = build_callback_context(app)

    with mock.patch.object(error_handler, "handle_inactive_user", side_effect=RuntimeError("database down")):
        with pytest.raises(RuntimeError, match="database down"):
            await error_handler.handler(context, error, Env.PROD)

    context.api.assert_method_just_called("answer_callback_query")


# --- Pending deletion handling ---


async def test_pending_deletion_answers_callback_query_with_alert(
    app: StubMitupApp, mock_session: MockDbSession, metrics: MetricAssertions
):
    """A callback query from a marked user is answered with the alert and nothing else happens."""
    context = build_callback_context(app)

    await error_handler.handler(context, UserPendingDeletion(123, "es"), Env.PROD)
    await context.metrics.flush()

    context.api.assert_answer_callback_query_called(
        context.telegram_update, text=PrivacyMessages.PENDING_DELETION_ALERT.text(lang="es"), show_alert=True
    )
    context.api.assert_send_message_not_called()
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)


async def test_pending_deletion_replies_to_message_updates(
    app: StubMitupApp, mock_session: MockDbSession, metrics: MetricAssertions
):
    """A message update has no callback query to answer, so the alert is sent as a plain message."""
    context = build_message_context(app)

    await error_handler.handler(context, UserPendingDeletion(123, "en"), Env.PROD)
    await context.metrics.flush()

    context.api.assert_send_message_called(
        context.telegram_update, PrivacyMessages.PENDING_DELETION_ALERT.rich(lang="en")
    )
    context.api.assert_method_just_called("answer_callback_query", times=0)
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)


async def test_pending_deletion_answers_inline_queries_with_no_results(
    app: StubMitupApp, mock_session: MockDbSession, metrics: MetricAssertions
):
    """An inline query from a marked user is answered empty so the client spinner clears."""
    context = build_inline_context(app)

    await error_handler.handler(context, UserPendingDeletion(123, "en"), Env.PROD)
    await context.metrics.flush()

    context.api.assert_answer_inline_query_called(context.telegram_update, results=[], cache_time=0)
    context.api.assert_send_message_not_called()
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)


async def test_pending_deletion_does_not_change_user_status(
    context: StubMitupContext, user: User, mock_session: MockDbSession
):
    """Unlike InactiveUserInteraction, the pending-deletion branch must not touch the user row:
    the DELETION_REQUESTED status is what the cleanup run keys on."""
    user.status = UserStatus.DELETION_REQUESTED
    mock_session.add_object(user, query_field="tg_user_id")

    await error_handler.handler(context, UserPendingDeletion(user.tg_user_id, "en"), Env.PROD)

    assert user.status is UserStatus.DELETION_REQUESTED


async def test_pending_deletion_suppresses_delivery_failures(app: StubMitupApp, mock_session: MockDbSession):
    """Delivery is best-effort: a failing answer must not escape as a second fault."""
    context = build_callback_context(app)
    context.api.mock_method("answer_callback_query").side_effect = TelegramError("answer failed")

    # Must not raise a second exception.
    await error_handler.handler(context, UserPendingDeletion(123, "en"), Env.PROD)


async def test_pending_deletion_returns_early_when_no_update(app: StubMitupApp, mock_session: MockDbSession):
    """When the context has no telegram update, the branch is a no-op (no send, no raise)."""
    context = build_message_context(app)
    # telegram_update is typed Update, but production reads it as Update | None and short-circuits on
    # None. Forcing None here is the only way to exercise that branch; it is an intentional test-only
    # violation, not a ty false positive, so it is exempted from requiring a tracking issue.
    context.telegram_update = None  # ty: ignore[invalid-assignment]  # nolink: intentional — exercising the None short-circuit branch

    await error_handler.handler(context, UserPendingDeletion(123, "en"), Env.PROD)

    context.api.assert_method_just_called("send_message", times=0)
    context.api.assert_method_just_called("answer_callback_query", times=0)


# --- Missing account handling in the bot's own chat ---


def build_localized_callback_context(app: StubMitupApp, language_code: str) -> StubMitupContext:
    """A bot-chat button press from a client asking for `language_code`."""
    update = create_update(UpdateRequest(callback_query=True, language_code=language_code))
    return build_context(update, app)


async def test_user_not_found_replaces_the_bot_chat_screen_without_a_keyboard(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient, metrics: MetricAssertions
):
    """The tapped screen becomes the notice alone: with no account row, every button on it would
    raise `UserNotFound` again, so the only way forward is the /start the text names. The tap is
    answered once with no text, since the notice already says what happened, so the button stops
    loading."""
    context = build_callback_context(app, metrics_client)

    outcome = await error_handler.handler(context, UserNotFound(DEFAULT_USER_ID), Env.PROD)
    await context.metrics.flush()

    context.api.assert_edit_message_called(
        context.telegram_update, CommonMessages.ACCOUNT_NOT_FOUND.rich(lang=TranslationEngine.FALLBACK_LANG)
    )
    delivered = context.api.call_args("edit_message").kwargs["view"]
    assert isinstance(delivered, RichContent), "bare content is what leaves the replacement keyboard-free"
    context.api.assert_answer_callback_query_called(context.telegram_update, text="", show_alert=False)
    assert outcome == FaultOutcome(0)
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)


async def test_user_not_found_replies_to_bot_chat_message_updates(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient, metrics: MetricAssertions
):
    """A message update has no screen of ours to replace, so the notice arrives as a fresh reply."""
    context = build_message_context(app, metrics_client)

    outcome = await error_handler.handler(context, UserNotFound(DEFAULT_USER_ID), Env.PROD)
    await context.metrics.flush()

    context.api.assert_send_message_called(
        context.telegram_update, CommonMessages.ACCOUNT_NOT_FOUND.rich(lang=TranslationEngine.FALLBACK_LANG)
    )
    context.api.assert_method_just_called("answer_callback_query", times=0)
    assert outcome == FaultOutcome(0)
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)


async def test_user_not_found_renders_in_the_client_language(app: StubMitupApp, mock_session: MockDbSession):
    """The row that would carry a stored language is gone, so the notice follows the client's
    `language_code`, normalized to a supported locale exactly as it is at registration."""
    context = build_localized_callback_context(app, "es-MX")

    await error_handler.handler(context, UserNotFound(DEFAULT_USER_ID), Env.PROD)

    context.api.assert_edit_message_called(context.telegram_update, CommonMessages.ACCOUNT_NOT_FOUND.rich(lang="es_ES"))


async def test_user_not_found_is_recorded_as_a_handled_rejection(app: StubMitupApp, mock_session: MockDbSession):
    """One warning names the decision; the ambient contextvars already carry who and where.

    It is the only record the bot-chat rejection produces, which is what separates a normal deletion
    from the fault an unguarded surface raises through the same exception class.
    """
    context = build_callback_context(app)

    with capture_logs() as logs:
        await error_handler.handler(context, UserNotFound(DEFAULT_USER_ID), Env.PROD)

    rejections = [entry for entry in logs if entry["event"] == ACCOUNT_NOT_FOUND_LOG_EVENT]
    assert len(rejections) == 1, f"captured {[entry['event'] for entry in logs]}"
    assert rejections[0]["log_level"] == "warning"
    assert rejections[0]["reason"] == ACCOUNT_NOT_FOUND_LOG_REASON
    assert not [entry for entry in logs if entry["log_level"] in {"error", "critical"}]


async def test_user_not_found_suppresses_delivery_failures(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient, metrics: MetricAssertions
):
    """Delivery is best-effort: a failing edit must not escape as a second fault."""
    context = build_callback_context(app, metrics_client)
    context.api.mock_method("edit_message").side_effect = TelegramError("edit failed")

    with capture_logs() as logs:
        # Must not raise a second exception.
        outcome = await error_handler.handler(context, UserNotFound(DEFAULT_USER_ID), Env.PROD)
    await context.metrics.flush()

    context.api.assert_answer_callback_query_called(context.telegram_update, text="", show_alert=False)

    swallowed = next(
        entry for entry in logs if entry["event"] == "Failed to deliver the missing-account notice to the user"
    )
    assert swallowed["log_level"] == "warning"
    assert swallowed["reason"] == "account_notice_undeliverable"
    assert outcome == FaultOutcome(0)
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)


async def test_user_not_found_replaces_the_screen_when_the_tap_answer_is_refused(
    app: StubMitupApp, mock_session: MockDbSession
):
    """A refused answer is logged and does not keep the notice from replacing the screen."""
    context = build_callback_context(app)
    context.api.mock_method("answer_callback_query").side_effect = TelegramError("answer failed")

    with capture_logs() as logs:
        outcome = await error_handler.handler(context, UserNotFound(DEFAULT_USER_ID), Env.PROD)

    context.api.assert_edit_message_called(
        context.telegram_update, CommonMessages.ACCOUNT_NOT_FOUND.rich(lang=TranslationEngine.FALLBACK_LANG)
    )
    refused = next(entry for entry in logs if entry["event"] == "Failed to answer the tapped button")
    assert refused["log_level"] == "warning"
    assert refused["reason"] == "tap_answer_undeliverable"
    assert outcome == FaultOutcome(0)


async def test_the_screen_does_not_wait_for_a_slow_tap_answer(app: StubMitupApp, mock_session: MockDbSession):
    """The answer can be retried for many seconds, so the notice goes out while it is still pending.

    The answer here finishes only after the edit has been made. Awaited first, it would time out
    waiting for an edit that never starts, and the log would not show the edit ahead of it.
    """
    context = build_callback_context(app)
    edited = asyncio.Event()
    order: list[str] = []

    async def slow_answer(**kwargs: object):
        await asyncio.wait_for(edited.wait(), timeout=1)
        order.append("answered")

    async def edit(**kwargs: object):
        order.append("edited")
        edited.set()

    context.api.mock_method("answer_callback_query").side_effect = slow_answer
    context.api.mock_method("edit_message").side_effect = edit

    await error_handler.handler(context, UserNotFound(DEFAULT_USER_ID), Env.PROD)

    assert order == ["edited", "answered"]


@pytest.mark.filterwarnings("ignore:.*InaccessibleMessage.*:telegram.warnings.PTBUserWarning")
async def test_user_not_found_on_an_inaccessible_message_sends_the_notice_as_a_new_message(
    app: StubMitupApp, mock_session: MockDbSession
):
    """A message Telegram no longer gives the bot cannot be edited, so in the bot chat the notice is
    sent as a new one; the tap is still answered."""
    context = build_inaccessible_message_tap_context(app)

    await error_handler.handler(context, UserNotFound(DEFAULT_USER_ID), Env.PROD)

    notice = CommonMessages.ACCOUNT_NOT_FOUND.rich(lang=TranslationEngine.FALLBACK_LANG)
    # The typed helper requires an `effective_message`, which this update lacks; the real send only needs the chat.
    context.api.mock_method("send_message").assert_awaited_once_with(update=context.telegram_update, view=notice)
    context.api.assert_edit_message_not_called()
    context.api.assert_answer_callback_query_called(context.telegram_update, text="", show_alert=False)


# --- Unreachable-user handling in the bot's own chat ---

# The two errors a send into the caller's own chat answers when the caller cannot be reached: a
# block, and an account that no longer exists (seen in prod when Telegram removes an account
# between its /start and the bot's reply).
UNREACHABLE_ERRORS = [
    pytest.param(Forbidden("bot was blocked by the user"), "bot_blocked_by_user", id="blocked"),
    pytest.param(BadRequest("Chat not found"), "caller_chat_gone", id="chat_gone"),
]


@pytest.mark.parametrize(
    "error, alert",
    [
        (Forbidden("bot was blocked by the user"), CommonMessages.BOT_BLOCKED_ALERT.text(lang="es")),
        (
            BadRequest("Chat not found"),
            CommonMessages.CHAT_NOT_STARTED_ALERT.text(lang="es", bot_handle=bot_links.bot_handle()),
        ),
    ],
    ids=["blocked", "chat_gone"],
)
async def test_unreachable_user_tap_is_answered_with_the_alert_and_no_fault(
    error: Exception,
    alert: str,
    app: StubMitupApp,
    mock_session: MockDbSession,
    metrics_client: MetricsClient,
    metrics: MetricAssertions,
):
    """The alert rides the callback query, the only reply that can still land, rendered in the
    caller's stored language. For a gone chat even that render fails in production; delivery being
    best-effort is pinned separately below."""
    user = create_user(id=1, tg_user_id=DEFAULT_USER_ID, settings=create_settings(language="es"))
    mock_session.add_user(user)
    context = build_callback_context(app, metrics_client)

    outcome = await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    context.api.assert_answer_callback_query_called(context.telegram_update, text=alert, show_alert=True)
    context.api.assert_send_message_not_called()
    assert outcome == FaultOutcome(0)
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)


@pytest.mark.parametrize("error, reason", UNREACHABLE_ERRORS)
async def test_unreachable_user_is_marked_left(
    error: Exception, reason: str, app: StubMitupApp, user: User, mock_session: MockDbSession, metrics: MetricAssertions
):
    """An unreachable caller proved so exactly like a refused proactive DM: the same MEMBER to LEFT
    transition runs."""
    assert user.status is UserStatus.MEMBER
    mock_session.add_object(user, query_field="tg_user_id")
    context = build_callback_context(app)

    with capture_logs() as logs:
        await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    assert user.status is UserStatus.LEFT
    changed = next(entry for entry in logs if entry["event"] == "User status changed")
    assert changed["reason"] == "interaction_unreachable"
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)


@pytest.mark.parametrize("error, reason", UNREACHABLE_ERRORS)
async def test_unreachable_user_is_recorded_as_a_handled_rejection(
    error: Exception, reason: str, app: StubMitupApp, mock_session: MockDbSession
):
    """One warning names the decision under one event name, with `reason` telling the block apart
    from the vanished account; no error line reads as a bot defect."""
    context = build_callback_context(app)

    with capture_logs() as logs:
        await error_handler.handler(context, error, Env.PROD)

    rejections = [entry for entry in logs if entry["event"] == PRIVATE_MESSAGE_REFUSED_EVENT]
    assert len(rejections) == 1, f"captured {[entry['event'] for entry in logs]}"
    assert rejections[0]["log_level"] == "warning"
    assert rejections[0]["reason"] == reason
    assert not [entry for entry in logs if entry["log_level"] in {"error", "critical"}]


@pytest.mark.parametrize("error, reason", UNREACHABLE_ERRORS)
async def test_unreachable_user_message_update_is_not_answered(
    error: Exception, reason: str, app: StubMitupApp, mock_session: MockDbSession
):
    """With no callback query there is nothing to deliver, and the interaction still closes handled."""
    context = build_message_context(app)

    outcome = await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    context.api.assert_method_just_called("answer_callback_query", times=0)
    context.api.assert_send_message_not_called()
    assert outcome == FaultOutcome(0)


@pytest.mark.parametrize("error, reason", UNREACHABLE_ERRORS)
async def test_unreachable_user_suppresses_delivery_failures(
    error: Exception, reason: str, app: StubMitupApp, mock_session: MockDbSession
):
    """Delivery is best-effort: a failing alert must not escape as a second fault. For a gone chat
    this is the path production actually takes, since no send into it can succeed."""
    context = build_callback_context(app)
    context.api.mock_method("answer_callback_query").side_effect = TelegramError("answer failed")

    with capture_logs() as logs:
        # Must not raise a second exception.
        outcome = await error_handler.handler(context, error, Env.PROD)

    swallowed = next(
        entry for entry in logs if entry["event"] == "Failed to deliver the unreachable-user alert to the user"
    )
    assert swallowed["log_level"] == "warning"
    assert swallowed["reason"] == "unreachable_alert_undeliverable"
    assert outcome == FaultOutcome(0)


@pytest.mark.parametrize(
    "error, error_type",
    [
        pytest.param(Forbidden("bot was kicked from the group chat"), "telegram.error.Forbidden", id="forbidden"),
        pytest.param(BadRequest("Chat not found"), "telegram.error.BadRequest", id="chat_gone"),
    ],
)
async def test_unreachable_errors_outside_the_bot_chat_stay_faults(
    error: Exception,
    error_type: str,
    app: StubMitupApp,
    mock_session: MockDbSession,
    metrics_client: MetricsClient,
    metrics: MetricAssertions,
):
    """From a group these errors mean a handler wrote into a chat the bot no longer belongs to:
    nobody's own chat refused the send, so the invocation falls through to the fault
    classification."""
    context = build_card_context(app, Chat.GROUP, metrics_client)

    outcome = await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    assert outcome == FaultOutcome(1, {"error_type": error_type})
    metrics.assert_not_emitted(name=MetricKey.FAULT)


async def test_a_bad_request_about_a_message_stays_a_fault_in_the_bot_chat(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient
):
    """A BadRequest whose "not found" is about a message, not the caller's chat, is a real defect
    and must keep faulting even in the bot's own chat."""
    context = build_callback_context(app, metrics_client)

    outcome = await error_handler.handler(context, BadRequest("Message to delete not found"), Env.PROD)
    await context.metrics.flush()

    assert outcome == FaultOutcome(1, {"error_type": "telegram.error.BadRequest"})


# --- Missing account handling on an unguarded surface ---

# The classification an unguarded surface produces. Every surface outside the bot's own chat serves
# an unregistered caller itself before any code that can raise, so one
# reaching the error handler from there is a path that shipped without its guard. The error type is
# spelled out rather than derived from the class so a move between modules fails this assertion.
UNGUARDED_SURFACE_OUTCOME = FaultOutcome(1, {"error_type": "mitup_bot.exceptions.UserNotFound"})

# The two ways a tapped card can fail to be in the bot's own chat: it sits in a group, or it is an
# inline message that carries no chat at all and so could be sitting anywhere. The builders are
# wrapped in lambdas because they are defined further down the module, alongside the other ones.
CARDS_OUTSIDE_THE_BOT_CHAT = [
    pytest.param(lambda app, metrics: build_card_context(app, Chat.GROUP, metrics), id="group_card"),
    pytest.param(lambda app, metrics: build_inline_card_context(app, metrics), id="inline_card"),
]


def build_group_message_context(app: StubMitupApp, metrics: MetricsClient | None = None) -> StubMitupContext:
    """A plain message sent in a group the bot sits in, rather than in its own chat."""
    update = create_update(UpdateRequest(message=True), tg_chat=Chat(id=DEFAULT_CHAT_ID, type=Chat.GROUP))
    return build_context(update, app, metrics=metrics)


@pytest.mark.parametrize("build_card", CARDS_OUTSIDE_THE_BOT_CHAT)
async def test_user_not_found_on_a_card_outside_the_bot_chat_alerts_and_faults(
    build_card: Callable[[StubMitupApp, MetricsClient], StubMitupContext],
    app: StubMitupApp,
    mock_session: MockDbSession,
    metrics_client: MetricsClient,
    metrics: MetricAssertions,
):
    """The caller gets the terse alert, the card is left alone, and the invocation closes as a fault.

    The /start notice would be wrong here twice over: the card sits in a conversation between people,
    and the command it names would go to that chat rather than to the bot. Nothing is sent either,
    since a main-menu redirect would post into somebody else's chat.
    """
    context = build_card(app, metrics_client)

    outcome = await error_handler.handler(context, UserNotFound(DEFAULT_USER_ID), Env.PROD)
    await context.metrics.flush()

    context.api.assert_answer_callback_query_called(
        context.telegram_update,
        text=CommonMessages.UNEXPECTED_ERROR_ALERT.text(lang=TranslationEngine.FALLBACK_LANG),
        show_alert=True,
    )
    context.api.assert_edit_message_not_called()
    context.api.assert_send_message_not_called()
    assert outcome == UNGUARDED_SURFACE_OUTCOME
    # The classification travels back to `callback_with_metrics`, which owns the one emission.
    metrics.assert_not_emitted(name=MetricKey.FAULT)


async def test_user_not_found_faults_an_inline_query_and_clears_the_spinner(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient, metrics: MetricAssertions
):
    """An inline query can only be answered with results, so it gets none and the invocation faults."""
    context = build_inline_context(app, metrics_client)

    outcome = await error_handler.handler(context, UserNotFound(DEFAULT_USER_ID), Env.PROD)
    await context.metrics.flush()

    context.api.assert_answer_inline_query_called(context.telegram_update, results=[], cache_time=0)
    context.api.assert_send_message_not_called()
    context.api.assert_method_just_called("answer_callback_query", times=0)
    assert outcome == UNGUARDED_SURFACE_OUTCOME
    metrics.assert_not_emitted(name=MetricKey.FAULT)


async def test_user_not_found_in_a_group_message_is_answered_with_nothing(
    app: StubMitupApp, mock_session: MockDbSession
):
    """A group message carries no answer that would not post into somebody else's chat.

    So the fault is recorded and the chat is left untouched: there is no callback query to alert and
    no inline query to empty.
    """
    context = build_group_message_context(app)

    outcome = await error_handler.handler(context, UserNotFound(DEFAULT_USER_ID), Env.PROD)
    await context.metrics.flush()

    context.api.assert_send_message_not_called()
    context.api.assert_edit_message_not_called()
    context.api.assert_method_just_called("answer_callback_query", times=0)
    context.api.assert_method_just_called("answer_inline_query", times=0)
    assert outcome == UNGUARDED_SURFACE_OUTCOME


async def test_user_not_found_faults_when_there_is_no_update(app: StubMitupApp, mock_session: MockDbSession):
    """An invocation with no update cannot be placed in the bot's chat, so it is not answered as one.

    There is nothing to deliver to either, so the fault classification is the whole outcome.
    """
    context = build_message_context(app)
    # telegram_update is typed Update, but production reads it as Update | None and short-circuits on
    # None. Forcing None here is the only way to exercise that branch; it is an intentional test-only
    # violation, not a ty false positive, so it is exempted from requiring a tracking issue.
    context.telegram_update = None  # ty: ignore[invalid-assignment]  # nolink: intentional — exercising the None short-circuit branch

    with capture_logs() as logs:
        outcome = await error_handler.handler(context, UserNotFound(DEFAULT_USER_ID), Env.PROD)

    assert outcome == UNGUARDED_SURFACE_OUTCOME
    assert not [entry for entry in logs if entry["event"] == ACCOUNT_NOT_FOUND_LOG_EVENT]
    context.api.assert_method_just_called("send_message", times=0)
    context.api.assert_method_just_called("edit_message", times=0)


async def test_user_not_found_on_an_unguarded_surface_uses_the_shared_fault_line(
    app: StubMitupApp, mock_session: MockDbSession
):
    """The unguarded path is recorded on the one `log.error` every fault shares, not a second site.

    The handled bot-chat rejection writes its own warning and no error at all, so the line a
    `UserNotFound` lands on is what tells a normal deletion apart from a missing guard.
    """
    context = build_card_context(app, Chat.GROUP)
    error = UserNotFound(DEFAULT_USER_ID)

    with capture_logs() as logs:
        await error_handler.handler(context, error, Env.PROD)

    faults = [entry for entry in logs if entry["event"] == "An error occurred while handling the update"]
    assert len(faults) == 1, f"captured {[entry['event'] for entry in logs]}"
    assert faults[0]["log_level"] == "error"
    assert faults[0]["exc_info"] is error
    assert faults[0]["error_type"] == "mitup_bot.exceptions.UserNotFound"
    assert not [entry for entry in logs if entry["event"] == ACCOUNT_NOT_FOUND_LOG_EVENT]


async def test_user_not_found_on_an_unguarded_surface_emits_one_fault_sample(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient, metrics: MetricAssertions
):
    """The classification reaches the registry, which writes the invocation's single `Fault` sample.

    `MitupCriticalFaultRate` reads that sample's SampleCount as its denominator, so the unguarded
    path has to close on exactly one record, at 1, naming the class that produced it.
    """
    context = build_card_context(app, Chat.GROUP, metrics_client)

    async def unguarded_callback(update: Update, ctx: StubMitupContext):
        raise UserNotFound(DEFAULT_USER_ID)

    wrapped = callback_with_metrics(MainMenuHandlerId.MAIN_MENU_CALLBACK, "Callback", unguarded_callback, Env.PROD)
    with suppress(ApplicationHandlerStop):
        await wrapped(context.telegram_update, context)

    metrics.assert_emitted(name=MetricKey.FAULT, value=1, times=1, exception=UserNotFound)
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=0)


# --- Meeting guard rejections ---

BACK_ROWS: Keyboard = [[ButtonConfig(text="Back to the list", callback_data=cb.SHOW_ACTIVE_MEETING_PAGE.with_id(1))]]

# The one flow that opts into a context sentence today; any MessageBase member would do here.
INVITE_FLOW_CONTEXT = MeetingInviteMessages.FLOW_CONTEXT


def finished_screen(lang: str) -> MitupView:
    return MitupView(
        message=MeetingDisplayMessages.FINISHED_BANNER.rich(lang=lang), menu=factory.main_menu_back_rows(lang)
    )


def meeting_rejections() -> list[tuple[MeetingAccessError, MitupView]]:
    """Every rejection `guards.meeting` raises, paired with the screen that answers it."""
    ctx = RenderContext(lang="en")
    return [
        (
            MeetingGoneError(meeting_id=7, action="Edit title", user_db_id=1, lang="en", keyboard=BACK_ROWS),
            factory.deleted_meeting_view(ctx, back_rows=BACK_ROWS),
        ),
        (
            MeetingGoneError(meeting_id=7, action="Edit title", user_db_id=1, lang="en"),
            factory.deleted_meeting_view(ctx),
        ),
        (
            MeetingNotOwnedError(meeting_id=7, action="Edit title", user_db_id=1, lang="en"),
            factory.main_menu_view(ctx),
        ),
        (
            MeetingInactiveOwnerError(meeting_id=7, action="Edit title", user_db_id=1, lang="en", keyboard=BACK_ROWS),
            factory.reactivation_prompt_view(ctx, meeting_id=7, back_rows=BACK_ROWS),
        ),
        (
            MeetingInactiveOwnerError(meeting_id=7, action="Edit title", user_db_id=1, lang="en"),
            factory.reactivation_prompt_view(ctx, meeting_id=7),
        ),
        (
            MeetingFinishedError(meeting_id=7, action="Show meeting", user_db_id=1, lang="en"),
            finished_screen("en"),
        ),
    ]


REJECTION_PARAMS = [
    pytest.param(error, view, id=f"{type(error).__name__}{'_with_back_rows' if error.keyboard else ''}")
    for error, view in meeting_rejections()
]


@pytest.mark.parametrize("error, expected_view", REJECTION_PARAMS)
async def test_meeting_rejection_edits_the_message_for_callback_queries(
    app: StubMitupApp, mock_session: MockDbSession, error: MeetingAccessError, expected_view: MitupView
):
    """A tapped button is answered in place, so the rejection replaces the screen it came from."""
    context = build_callback_context(app)

    await error_handler.handler(context, error, Env.PROD)

    context.api.assert_edit_message_called(context.telegram_update, expected_view)
    context.api.assert_send_message_not_called()


@pytest.mark.parametrize("error, expected_view", REJECTION_PARAMS)
async def test_meeting_rejection_replies_to_message_updates(
    app: StubMitupApp, mock_session: MockDbSession, error: MeetingAccessError, expected_view: MitupView
):
    """A message update has no message of ours to replace, so the rejection is a fresh reply."""
    context = build_message_context(app)

    await error_handler.handler(context, error, Env.PROD)

    context.api.assert_send_message_called(context.telegram_update, expected_view)
    context.api.assert_edit_message_not_called()


async def test_meeting_rejection_renders_in_the_language_the_error_carries(
    app: StubMitupApp, mock_session: MockDbSession
):
    """The guard puts the acting user's language on the exception, sparing the renderer a DB round-trip."""
    context = build_callback_context(app)

    await error_handler.handler(
        context, MeetingNotOwnedError(meeting_id=7, action="Edit title", user_db_id=1, lang="es"), Env.PROD
    )

    context.api.assert_edit_message_called(context.telegram_update, factory.main_menu_view(RenderContext(lang="es")))


async def test_meeting_rejection_keeps_the_admin_row_for_admins(app: StubMitupApp, mock_session: MockDbSession):
    """The redirect is built for the acting user, so an admin still sees the Admin row on it."""
    context = build_callback_context(app)
    context.bot_data[BOT_CONFIG_KEY] = create_bot_config([DEFAULT_USER_ID])

    await error_handler.handler(
        context, MeetingNotOwnedError(meeting_id=7, action="Edit title", user_db_id=1, lang="en"), Env.PROD
    )

    context.api.assert_edit_message_called(
        context.telegram_update, factory.main_menu_view(RenderContext(lang="en", is_admin=True))
    )


@pytest.mark.parametrize("error, expected_view", REJECTION_PARAMS)
async def test_meeting_rejection_closes_the_interaction_without_a_fault(
    context: StubMitupContext,
    mock_session: MockDbSession,
    metrics: MetricAssertions,
    error: MeetingAccessError,
    expected_view: MitupView,
):
    """A stale button is an expected outcome: the interaction closes on FAULT=0, like a completed
    handler. The classification travels back to `callback_with_metrics`, which owns the emission."""
    outcome = await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    assert outcome == FaultOutcome(0)
    metrics.assert_not_emitted(name=MetricKey.FAULT)


async def test_meeting_not_owned_is_counted(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    """The ownership rejection is the only one with a counter of its own."""
    error = MeetingNotOwnedError(meeting_id=7, action="Edit title", user_db_id=1, lang="en")

    await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    metrics.assert_emitted(name=MetricKey.MEETING_NOT_OWNED, value=1)


async def test_meeting_gone_does_not_touch_the_ownership_counter(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    error = MeetingGoneError(meeting_id=7, action="Edit title", user_db_id=1, lang="en")

    await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    metrics.assert_not_emitted(name=MetricKey.MEETING_NOT_OWNED, value=1)


async def test_meeting_finished_answers_a_participant_without_an_ownership_rejection(
    app: StubMitupApp, mock_session: MockDbSession, metrics: MetricAssertions
):
    """A participant opening a meeting that has finished is told so, in their language, and nothing
    counts it as a tap on somebody else's meeting."""
    context = build_callback_context(app)
    error = MeetingFinishedError(meeting_id=7, action="Show meeting", user_db_id=1, lang="es")

    with capture_logs() as logs:
        outcome = await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    context.api.assert_edit_message_called(context.telegram_update, finished_screen("es"))
    assert outcome == FaultOutcome(0)
    metrics.assert_not_emitted(name=MetricKey.MEETING_NOT_OWNED)
    rejections = [entry for entry in logs if entry["event"] == "Rejected meeting action"]
    assert [(entry["log_level"], entry["reason"]) for entry in rejections] == [("info", "meeting_finished")]
    assert [entry for entry in logs if entry["log_level"] == "warning"] == []


# Every rejection, the level it is recorded at, and the machine value that tells it from the
# others. A stale or forged button is an anomaly; the reactivation prompt and the two finished
# screens are what the system produces on purpose.
MEETING_REJECTION_LINES: list[tuple[MeetingAccessError, str, str]] = [
    (MeetingGoneError(meeting_id=7, action="open", user_db_id=1, lang="en"), "warning", "meeting_not_found"),
    (MeetingNotOwnedError(meeting_id=7, action="edit", user_db_id=1, lang="en"), "warning", "meeting_not_owned"),
    (
        MeetingInactiveOwnerError(meeting_id=7, action="edit", user_db_id=1, lang="en"),
        "info",
        "meeting_inactive_and_owned",
    ),
    (MeetingFinishedError(meeting_id=7, action="open", user_db_id=1, lang="en"), "info", "meeting_finished"),
    (SharedMeetingGoneError(meeting_id=7, action="join", user_db_id=1, lang="en"), "warning", "shared_message_stale"),
    (
        SharedMeetingDeniedError(meeting_id=7, action="join", user_db_id=1, lang="en"),
        "warning",
        "shared_tap_unauthorized",
    ),
    (
        SharedMeetingFinishedError(meeting_id=7, action="join", user_db_id=1, lang="en"),
        "info",
        "shared_meeting_finished",
    ),
]


@pytest.mark.parametrize(
    "error, level, reason",
    MEETING_REJECTION_LINES,
    ids=[type(error).__name__ for error, _, _ in MEETING_REJECTION_LINES],
)
async def test_every_meeting_rejection_is_recorded_under_one_countable_event(
    error: MeetingAccessError, level: str, reason: str, context: StubMitupContext, mock_session: MockDbSession
):
    """One constant event name for every rejection, so they can be counted and grouped by cause."""
    with capture_logs() as logs:
        await error_handler.handler(context, error, Env.PROD)

    rejections = [entry for entry in logs if entry["event"] == "Rejected meeting action"]
    assert len(rejections) == 1
    assert rejections[0]["log_level"] == level
    assert rejections[0]["reason"] == reason
    assert rejections[0]["meeting_id"] == 7
    assert rejections[0]["error_type"] == f"mitup_bot.exceptions.{type(error).__name__}"


def test_every_meeting_rejection_has_a_reason():
    """A subclass added without a reason would log a KeyError instead of the rejection."""
    families = (*MeetingAccessError.__subclasses__(), *SharedMeetingError.__subclasses__())
    concrete: set[type] = {cls for cls in families if not cls.__subclasses__()}

    assert concrete == set(error_handler.MEETING_REJECTION_REASONS)


def rejection_screens(flow_context: MessageBase | None) -> list[tuple[MeetingAccessError, MitupView]]:
    """Each bot-chat rejection, paired with the screen it stands for before any sentence is appended."""
    ctx = RenderContext(lang="en")
    return [
        (
            MeetingGoneError(meeting_id=7, action="Edit title", user_db_id=1, lang="en", flow_context=flow_context),
            factory.deleted_meeting_view(ctx),
        ),
        (
            MeetingNotOwnedError(meeting_id=7, action="Edit title", user_db_id=1, lang="en", flow_context=flow_context),
            factory.main_menu_view(ctx),
        ),
        (
            MeetingInactiveOwnerError(
                meeting_id=7, action="Edit title", user_db_id=1, lang="en", flow_context=flow_context
            ),
            factory.reactivation_prompt_view(ctx, meeting_id=7),
        ),
        (
            MeetingFinishedError(
                meeting_id=7, action="Show meeting", user_db_id=1, lang="en", flow_context=flow_context
            ),
            finished_screen("en"),
        ),
    ]


FLOW_CONTEXT_PARAMS = [
    pytest.param(error, view, id=type(error).__name__) for error, view in rejection_screens(INVITE_FLOW_CONTEXT)
]

PLAIN_SCREEN_PARAMS = [pytest.param(error, view, id=type(error).__name__) for error, view in rejection_screens(None)]


@pytest.mark.parametrize("error, plain_view", FLOW_CONTEXT_PARAMS)
async def test_flow_context_adds_one_sentence_to_the_same_screen(
    app: StubMitupApp, mock_session: MockDbSession, error: MeetingAccessError, plain_view: MitupView
):
    """The flow sentence is appended to the screen the rejection already stands for: one reply, one edit."""
    context = build_callback_context(app)

    await error_handler.handler(context, error, Env.PROD)

    delivered: MitupView = context.api.call_args("edit_message").kwargs["view"]
    assert delivered.message.text == (f"{plain_view.message.text}\n\n{INVITE_FLOW_CONTEXT.text(lang='en')}")
    # The screen itself is untouched: same buttons, and the formatting of the original copy survives.
    assert delivered.menu == plain_view.menu
    assert delivered.message.html.startswith(plain_view.message.html)
    context.api.assert_method_just_called("edit_message", times=1)
    context.api.assert_send_message_not_called()


@pytest.mark.parametrize("error, plain_view", PLAIN_SCREEN_PARAMS)
async def test_rejection_without_a_flow_context_renders_the_screen_unchanged(
    app: StubMitupApp, mock_session: MockDbSession, error: MeetingAccessError, plain_view: MitupView
):
    """A call site that opts out gets the screen its rejection stands for, description untouched."""
    context = build_callback_context(app)

    await error_handler.handler(context, error, Env.PROD)

    context.api.assert_edit_message_called(context.telegram_update, plain_view)


async def test_meeting_rejection_on_a_tap_answers_it_silently_as_the_screen_is_replaced(
    app: StubMitupApp, mock_session: MockDbSession
):
    """The rejection screen says what happened, so the tap is answered once with no text."""
    context = build_callback_context(app)
    error = MeetingGoneError(meeting_id=7, action="Show meeting", user_db_id=1, lang="en")

    await error_handler.handler(context, error, Env.PROD)

    context.api.assert_answer_callback_query_called(context.telegram_update, text="", show_alert=False)
    context.api.assert_method_just_called("edit_message", times=1)


async def test_flow_context_renders_in_the_language_the_rejection_carries(
    app: StubMitupApp, mock_session: MockDbSession
):
    """The sentence is part of the screen, so it follows the screen's language, not the default."""
    context = build_callback_context(app)
    error = MeetingGoneError(
        meeting_id=7, action="invite users to a meeting", user_db_id=1, lang="es", flow_context=INVITE_FLOW_CONTEXT
    )

    await error_handler.handler(context, error, Env.PROD)

    delivered: MitupView = context.api.call_args("edit_message").kwargs["view"]
    assert delivered.message.text.endswith(INVITE_FLOW_CONTEXT.text(lang="es"))
    assert delivered.menu == factory.deleted_meeting_view(RenderContext(lang="es")).menu


async def test_meeting_inactive_owner_is_a_plain_screen(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    """Offering an owner the reactivation prompt says nothing about their intent: no warning, no counter."""
    error = MeetingInactiveOwnerError(meeting_id=7, action="Edit title", user_db_id=1, lang="en")

    with capture_logs() as logs:
        await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    metrics.assert_not_emitted(name=MetricKey.MEETING_NOT_OWNED, value=1)
    assert [entry for entry in logs if entry["log_level"] == "warning"] == []


# --- Shared-surface rejections ---


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=True)], indirect=True)
async def test_shared_meeting_gone_replaces_the_card(context: StubMitupContext, mock_session: MockDbSession):
    """A card that outlived its meeting is replaced by the deleted banner."""
    error = SharedMeetingGoneError(meeting_id=7, action="join or leave a meeting", user_db_id=1, lang="en")

    outcome = await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    context.api.assert_answer_callback_query_called(context.telegram_update, text="", show_alert=False)
    context.api.assert_edit_message_called(
        context.telegram_update,
        MitupView(
            message=MeetingDisplayMessages.DELETED_BANNER.rich(lang="en"),
            menu=factory.main_menu_back_rows("en"),
        ),
    )
    assert outcome == FaultOutcome(0)


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=True)], indirect=True)
async def test_shared_meeting_finished_replaces_the_card_with_the_finished_banner(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    """The banner replaces the card; in the bot's chat it keeps the way back to the main menu."""
    error = SharedMeetingFinishedError(meeting_id=7, action="join or leave a meeting", user_db_id=1, lang="es")

    await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    context.api.assert_answer_callback_query_called(context.telegram_update, text="", show_alert=False)
    context.api.assert_edit_message_called(
        context.telegram_update,
        MitupView(
            message=MeetingDisplayMessages.FINISHED_BANNER.rich(lang="es"),
            menu=factory.main_menu_back_rows("es"),
        ),
    )
    metrics.assert_not_emitted(name=MetricKey.UNAUTHORIZED_MEETING_CALLBACK, value=1)


SHARED_BANNERS: list[tuple[SharedMeetingError, MeetingDisplayMessages]] = [
    (
        SharedMeetingGoneError(meeting_id=7, action="join or leave a meeting", user_db_id=1, lang="en"),
        MeetingDisplayMessages.DELETED_BANNER,
    ),
    (
        SharedMeetingFinishedError(meeting_id=7, action="join or leave a meeting", user_db_id=1, lang="en"),
        MeetingDisplayMessages.FINISHED_BANNER,
    ),
]

SHARED_BANNER_PARAMS = [pytest.param(error, banner, id=type(error).__name__) for error, banner in SHARED_BANNERS]


@pytest.mark.parametrize("error, banner", SHARED_BANNER_PARAMS)
@pytest.mark.parametrize("chat_type", [Chat.GROUP, Chat.SUPERGROUP, Chat.CHANNEL])
async def test_shared_banner_carries_no_keyboard_outside_the_bot_chat(
    app: StubMitupApp,
    mock_session: MockDbSession,
    error: SharedMeetingError,
    banner: MeetingDisplayMessages,
    chat_type: str,
):
    """A card in a conversation between people is replaced in place: the banner offers no navigation."""
    context = build_card_context(app, chat_type)

    await error_handler.handler(context, error, Env.PROD)

    context.api.assert_answer_callback_query_called(context.telegram_update, text="", show_alert=False)
    context.api.assert_edit_message_called(context.telegram_update, MitupView(message=banner.rich(lang="en"), menu=[]))


@pytest.mark.parametrize("error, banner", SHARED_BANNER_PARAMS)
async def test_shared_banner_offers_the_main_menu_in_the_bot_chat(
    app: StubMitupApp, mock_session: MockDbSession, error: SharedMeetingError, banner: MeetingDisplayMessages
):
    """In the bot's own chat the banner is the whole screen, so it leads somewhere."""
    context = build_card_context(app, Chat.PRIVATE)

    await error_handler.handler(context, error, Env.PROD)

    context.api.assert_answer_callback_query_called(context.telegram_update, text="", show_alert=False)
    context.api.assert_edit_message_called(
        context.telegram_update,
        MitupView(message=banner.rich(lang="en"), menu=factory.main_menu_back_rows("en")),
    )


@pytest.mark.parametrize("error, banner", SHARED_BANNER_PARAMS)
async def test_shared_banner_carries_no_keyboard_on_an_inline_card(
    app: StubMitupApp, mock_session: MockDbSession, error: SharedMeetingError, banner: MeetingDisplayMessages
):
    """A card shared as an inline message reports no chat at all, and can sit in any of them."""
    context = build_inline_card_context(app)
    assert context.telegram_update.effective_chat is None

    await error_handler.handler(context, error, Env.PROD)

    context.api.assert_answer_callback_query_called(context.telegram_update, text="", show_alert=False)
    context.api.assert_edit_message_called(context.telegram_update, MitupView(message=banner.rich(lang="en"), menu=[]))


async def test_shared_meeting_denied_keeps_the_card_untouched_in_the_bot_chat(
    app: StubMitupApp, mock_session: MockDbSession
):
    """The denial is an alert over an untouched card everywhere, the bot's own chat included."""
    context = build_card_context(app, Chat.PRIVATE)
    error = SharedMeetingDeniedError(meeting_id=7, action="join or leave a meeting", user_db_id=1, lang="en")

    await error_handler.handler(context, error, Env.PROD)

    context.api.assert_answer_callback_query_called(
        context.telegram_update, text=MeetingDisplayMessages.DELETED_BANNER.text(lang="en"), show_alert=True
    )
    context.api.assert_edit_message_not_called()


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=True)], indirect=True)
async def test_shared_meeting_denied_alerts_over_the_card_without_touching_it(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    """A denial leaves the card alone and says nothing about the meeting beyond the deleted copy."""
    error = SharedMeetingDeniedError(meeting_id=7, action="join or leave a meeting", user_db_id=1, lang="en")

    outcome = await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    context.api.assert_answer_callback_query_called(
        context.telegram_update, text=MeetingDisplayMessages.DELETED_BANNER.text(lang="en"), show_alert=True
    )
    context.api.assert_edit_message_not_called()
    metrics.assert_emitted(name=MetricKey.UNAUTHORIZED_MEETING_CALLBACK, value=1)
    assert outcome == FaultOutcome(0)


async def test_meeting_rejection_suppresses_delivery_failures(app: StubMitupApp, mock_session: MockDbSession):
    """Delivery is best-effort: a failing edit must not escape as a second, unhandled fault."""
    context = build_callback_context(app)
    context.api.mock_method("edit_message").side_effect = TelegramError("edit failed")

    # Must not raise a second exception.
    await error_handler.handler(
        context, MeetingNotOwnedError(meeting_id=7, action="Edit title", user_db_id=1, lang="en"), Env.PROD
    )


async def test_meeting_rejection_returns_early_when_no_update(app: StubMitupApp, mock_session: MockDbSession):
    """With no telegram update there is nothing to answer, and the branch is a no-op."""
    context = build_message_context(app)
    # telegram_update is typed Update, but production reads it as Update | None and short-circuits on
    # None. Forcing None here is the only way to exercise that branch; it is an intentional test-only
    # violation, not a ty false positive, so it is exempted from requiring a tracking issue.
    context.telegram_update = None  # ty: ignore[invalid-assignment]  # nolink: intentional — exercising the None short-circuit branch

    await error_handler.handler(
        context, MeetingNotOwnedError(meeting_id=7, action="Edit title", user_db_id=1, lang="en"), Env.PROD
    )

    context.api.assert_method_just_called("send_message", times=0)
    context.api.assert_edit_message_not_called()


async def test_handle_error_for_uncaght_exception(context: StubMitupContext, metrics: MetricAssertions):
    context.prepare_handler_metrics({"Handler": "SomeHandler", "HandlerType": "Callback"})

    try:
        # We need to raise the exception to have exec_info available when the error is handled
        raise RuntimeError()
    except RuntimeError:
        outcome = await error_handler.handler(context, RuntimeError(), Env.DEV)
        await context.metrics.flush()

    # A genuine fault classifies the invocation as 1 and names the exception class for the record
    # the infra alarms read. The class is a property: a metric name minted per exception class would
    # be a new billed series nothing charts. What the user did stays on the log line — see
    # test_handle_error_logs_the_exception. The wrapper that owns the invocation writes the sample.
    assert outcome == FaultOutcome(1, {"error_type": "builtins.RuntimeError"})
    metrics.assert_not_emitted(name=MetricKey.FAULT)
    metrics.assert_not_emitted(name=MetricKey.FAULT.with_prefix("RuntimeError"))


async def test_handle_error_logs_the_exception(context: StubMitupContext):
    """Every fault produces a structured error line with the traceback attached, in every env —
    the log-side record that carries the handler contextvars the EMF Fault record lacks."""
    context.prepare_handler_metrics({"Handler": "SomeHandler", "HandlerType": "Callback"})
    error = ValueError("boom")

    with capture_logs() as logs:
        await error_handler.handler(context, error, Env.PROD)

    fault_logs = [entry for entry in logs if entry["event"] == "An error occurred while handling the update"]
    assert len(fault_logs) == 1
    assert fault_logs[0]["log_level"] == "error"
    assert fault_logs[0]["exc_info"] is error
    assert fault_logs[0]["error_type"] == "builtins.ValueError"
    # The failure log carries the trigger and its context so a fault is debuggable from the log
    # alone (what the user sent or pressed, and who/where).
    assert fault_logs[0]["update_payload"] == fault_fields_from_update(context.telegram_update)
    assert "trigger_text" in fault_logs[0]["update_payload"] or "callback_data" in fault_logs[0]["update_payload"]


# --- Guard error handling ---

# Every guard exception must keep subclassing GuardError (so the error handler classifies it) and
# RuntimeError (so existing `except RuntimeError` behaviour is preserved). Reparenting these is the
# whole point of the feature; this guards against an accidental base change.
ALL_GUARD_ERRORS = [
    EffectiveUserNotSet,
    UserNotFound,
    EffectiveChatNotSet,
    EffectiveMessageNotSet,
    CallbackQueryNotSet,
    MalformedCallbackData,
    InlineQueryNotSetError,
    MeetingAccessError,
    MeetingGoneError,
    MeetingNotOwnedError,
    MeetingInactiveOwnerError,
    MeetingFinishedError,
]


@pytest.mark.parametrize("guard_error", ALL_GUARD_ERRORS)
def test_guard_errors_subclass_guard_error_and_runtime_error(guard_error: type[Exception]):
    assert issubclass(guard_error, GuardError)
    assert issubclass(guard_error, RuntimeError)


# Each builder takes the suite's `metrics_client` so a test asserting on the metric plane reads the
# same records the context writes to. Left unset, `build_context` mints a throwaway client and any
# assertion against the `metrics` fixture would pass vacuously.


def build_callback_context(app: StubMitupApp, metrics: MetricsClient | None = None) -> StubMitupContext:
    update = create_update(UpdateRequest(callback_query=True))
    return build_context(update, app, metrics=metrics)


def build_card_context(app: StubMitupApp, chat_type: str, metrics: MetricsClient | None = None) -> StubMitupContext:
    """A tap on a meeting card sitting in a chat of `chat_type`."""
    update = create_update(UpdateRequest(callback_query=True), tg_chat=Chat(id=DEFAULT_CHAT_ID, type=chat_type))
    return build_context(update, app, metrics=metrics)


def build_inline_card_context(app: StubMitupApp, metrics: MetricsClient | None = None) -> StubMitupContext:
    """A tap on a card shared through inline mode: Telegram sends its id, never the chat it sits in."""
    update = create_update(UpdateRequest(callback_query=cb.JOIN.with_id(7), from_bot_chat=False))
    return build_context(update, app, metrics=metrics)


def build_message_context(app: StubMitupApp, metrics: MetricsClient | None = None) -> StubMitupContext:
    update = create_update(UpdateRequest(message=True))
    return build_context(update, app, metrics=metrics)


def build_inline_context(app: StubMitupApp, metrics: MetricsClient | None = None) -> StubMitupContext:
    update = create_update(UpdateRequest(message=False, inline_query="123"))
    return build_context(update, app, metrics=metrics)


async def test_guard_error_emits_fault_metrics_and_notifies_user(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    """A GuardError must emit the single aggregate FAULT naming its class and redirect the user."""
    # No user registered -> resolve_lang falls back to the project default language.
    error = EffectiveMessageNotSet(context.telegram_update)

    outcome = await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    assert outcome == FaultOutcome(1, {"error_type": f"{EffectiveMessageNotSet.__module__}.EffectiveMessageNotSet"})
    metrics.assert_not_emitted(name=MetricKey.FAULT.with_prefix("EffectiveMessageNotSet"))

    fallback = TranslationEngine.FALLBACK_LANG
    expected_view = factory.main_menu_view(
        RenderContext(lang=fallback), message=CommonMessages.UNEXPECTED_ERROR.rich(lang=fallback)
    )
    context.api.assert_send_message_called(context.telegram_update, expected_view)


async def test_guard_error_uses_resolved_user_language(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    """When the effective user exists in the DB, the notification uses that user's language."""
    # The default update fixture carries tg_user_id=123; register a matching user with a Spanish setting.
    user = create_user(id=1, tg_user_id=123, settings=create_settings(language="es"))
    mock_session.add_user(user)

    await error_handler.handler(context, EffectiveMessageNotSet(context.telegram_update), Env.PROD)
    await context.metrics.flush()

    expected_view = factory.main_menu_view(
        RenderContext(lang="es"), message=CommonMessages.UNEXPECTED_ERROR.rich(lang="es")
    )
    context.api.assert_send_message_called(context.telegram_update, expected_view)


async def test_a_fault_offers_setup_to_someone_not_onboarded(context: StubMitupContext, mock_session: MockDbSession):
    """The notice in front of the offer promises no main menu, since none is shown."""
    user = create_user(id=1, tg_user_id=123, status=UserStatus.JOINED_ONLY, settings=create_settings(language="es"))
    mock_session.add_user(user)

    await error_handler.handler(context, ValueError("boom"), Env.PROD)

    notice = CommonMessages.UNEXPECTED_ERROR_ALERT.rich(lang="es")
    context.api.assert_send_message_called(context.telegram_update, factory.setup_offer_view("es", notice))


async def test_non_guard_error_emits_fault_and_notifies(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    """A plain (non-guard) error still emits the full fault metrics AND redirects the user to the
    main menu with the generic notice, since any fault otherwise strands them mid-action."""
    # No user registered -> resolve_lang falls back to the project default language.
    outcome = await error_handler.handler(context, ValueError("boom"), Env.PROD)
    await context.metrics.flush()

    assert outcome == FaultOutcome(1, {"error_type": "builtins.ValueError"})
    metrics.assert_not_emitted(name=MetricKey.FAULT.with_prefix("ValueError"))

    fallback = TranslationEngine.FALLBACK_LANG
    expected_view = factory.main_menu_view(
        RenderContext(lang=fallback), message=CommonMessages.UNEXPECTED_ERROR.rich(lang=fallback)
    )
    context.api.assert_send_message_called(context.telegram_update, expected_view)


async def test_fault_notification_failure_does_not_raise(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    """The post-fault user notification is best-effort: a delivery failure is swallowed, not re-raised
    as a second fault, and the invocation is still classified as one."""
    context.api.mock_method("send_message").side_effect = TelegramError("send failed")

    # Must not raise despite the failing delivery.
    outcome = await error_handler.handler(context, ValueError("boom"), Env.PROD)
    await context.metrics.flush()

    assert outcome == FaultOutcome(1, {"error_type": "builtins.ValueError"})


# --- Faults outside the bot chat ---

TIMED_OUT_OUTCOME = FaultOutcome(1, {"error_type": "telegram.error.TimedOut"})


def build_membership_context(app: StubMitupApp, chat_type: str) -> StubMitupContext:
    """The bot being added to a chat of `chat_type`: an update with a chat but no message."""
    bot_account = TgUser(id=999, first_name="Mitup", is_bot=True)
    update = Update(
        DEFAULT_MESSAGE_ID,
        my_chat_member=ChatMemberUpdated(
            chat=Chat(id=DEFAULT_CHAT_ID, type=chat_type),
            from_user=TgUser(**DEFAULT_TG_USER_PARAMS),
            date=DEFAULT_TEST_DATE,
            old_chat_member=ChatMemberLeft(user=bot_account),
            new_chat_member=ChatMemberMember(user=bot_account),
        ),
    )
    return build_context(update, app)


def called_api_methods(context: StubMitupContext) -> set[str]:
    return {name for name, method in context.api.mock_mapping.items() if method.called}


# Every surface where a new message would land in somebody else's chat, with the only calls the bot
# may make there: an alert the caller alone sees, an empty inline answer, or nothing.
SURFACES_OUTSIDE_THE_BOT_CHAT = [
    pytest.param(lambda app: build_card_context(app, Chat.GROUP), {"answer_callback_query"}, id="group_card"),
    pytest.param(build_inline_card_context, {"answer_callback_query"}, id="inline_card"),
    pytest.param(build_inline_context, {"answer_inline_query"}, id="inline_query"),
    pytest.param(build_group_message_context, set(), id="group_message"),
    pytest.param(lambda app: build_membership_context(app, Chat.GROUP), set(), id="group_membership_change"),
    pytest.param(lambda app: build_membership_context(app, Chat.PRIVATE), set(), id="bot_chat_membership_change"),
]


@pytest.mark.parametrize("build_surface, allowed_calls", SURFACES_OUTSIDE_THE_BOT_CHAT)
async def test_fault_outside_the_bot_chat_writes_nothing_into_the_chat(
    build_surface: Callable[[StubMitupApp], StubMitupContext],
    allowed_calls: set[str],
    app: StubMitupApp,
    mock_session: MockDbSession,
):
    context = build_surface(app)

    with capture_logs() as logs:
        outcome = await error_handler.handler(context, TimedOut(), Env.PROD)

    assert outcome == TIMED_OUT_OUTCOME
    assert called_api_methods(context) == allowed_calls
    assert not [entry for entry in logs if entry["log_level"] == "warning"]


@pytest.mark.parametrize("build_card", CARDS_OUTSIDE_THE_BOT_CHAT)
async def test_fault_on_a_card_outside_the_bot_chat_alerts_the_caller(
    build_card: Callable[[StubMitupApp, MetricsClient | None], StubMitupContext],
    app: StubMitupApp,
    mock_session: MockDbSession,
):
    context = build_card(app, None)

    await error_handler.handler(context, TimedOut(), Env.PROD)

    context.api.assert_answer_callback_query_called(
        context.telegram_update,
        text=CommonMessages.UNEXPECTED_ERROR_ALERT.text(lang=TranslationEngine.FALLBACK_LANG),
        show_alert=True,
    )


async def test_fault_alert_outside_the_bot_chat_uses_the_stored_language(
    app: StubMitupApp, mock_session: MockDbSession
):
    mock_session.add_user(create_user(id=1, tg_user_id=DEFAULT_USER_ID, settings=create_settings(language="es")))
    context = build_card_context(app, Chat.GROUP)

    await error_handler.handler(context, TimedOut(), Env.PROD)

    context.api.assert_answer_callback_query_called(
        context.telegram_update, text=CommonMessages.UNEXPECTED_ERROR_ALERT.text(lang="es"), show_alert=True
    )


async def test_fault_on_an_inline_query_clears_the_spinner(app: StubMitupApp, mock_session: MockDbSession):
    context = build_inline_context(app)

    await error_handler.handler(context, TimedOut(), Env.PROD)

    context.api.assert_answer_inline_query_called(context.telegram_update, results=[], cache_time=0)


def build_inaccessible_message_tap_context(app: StubMitupApp) -> StubMitupContext:
    """A tap in the bot chat on a message Telegram no longer shows the bot, so it has no `effective_message`."""
    private_chat = Chat(id=DEFAULT_CHAT_ID, type=Chat.PRIVATE)
    tap = CallbackQuery(
        id=str(DEFAULT_MESSAGE_ID),
        from_user=TgUser(**DEFAULT_TG_USER_PARAMS),
        chat_instance="inst",
        message=InaccessibleMessage(chat=private_chat, message_id=DEFAULT_MESSAGE_ID),
    )
    return build_context(Update(DEFAULT_MESSAGE_ID, callback_query=tap), app)


@pytest.mark.parametrize(
    "build_surface", [build_callback_context, build_message_context], ids=["bot_chat_tap", "bot_chat_message"]
)
async def test_fault_in_the_bot_chat_redirects_to_the_main_menu(
    build_surface: Callable[[StubMitupApp], StubMitupContext], app: StubMitupApp, mock_session: MockDbSession
):
    context = build_surface(app)

    outcome = await error_handler.handler(context, TimedOut(), Env.PROD)

    fallback = TranslationEngine.FALLBACK_LANG
    expected_view = factory.main_menu_view(
        RenderContext(lang=fallback), message=CommonMessages.UNEXPECTED_ERROR.rich(lang=fallback)
    )
    context.api.assert_send_message_called(context.telegram_update, expected_view)
    assert outcome == TIMED_OUT_OUTCOME


@pytest.mark.filterwarnings("ignore:.*InaccessibleMessage.*:telegram.warnings.PTBUserWarning")
async def test_fault_on_a_tap_on_an_inaccessible_bot_chat_message_redirects_to_the_main_menu(
    app: StubMitupApp, mock_session: MockDbSession
):
    context = build_inaccessible_message_tap_context(app)

    outcome = await error_handler.handler(context, TimedOut(), Env.PROD)

    fallback = TranslationEngine.FALLBACK_LANG
    expected_view = factory.main_menu_view(
        RenderContext(lang=fallback), message=CommonMessages.UNEXPECTED_ERROR.rich(lang=fallback)
    )
    context.api.assert_answer_callback_query_called(context.telegram_update, text="", show_alert=False)
    # The typed helper requires an `effective_message`, which this update lacks; the real send only needs the chat.
    context.api.mock_method("send_message").assert_awaited_once_with(update=context.telegram_update, view=expected_view)
    assert outcome == TIMED_OUT_OUTCOME


async def test_fault_in_the_bot_chat_still_sends_the_menu_when_the_tap_answer_is_refused(
    app: StubMitupApp, mock_session: MockDbSession
):
    """The menu is the message the caller is left with, so a refused answer must not take it along."""
    context = build_callback_context(app)
    context.api.mock_method("answer_callback_query").side_effect = TelegramError("answer failed")

    await error_handler.handler(context, TimedOut(), Env.PROD)

    fallback = TranslationEngine.FALLBACK_LANG
    context.api.assert_send_message_called(
        context.telegram_update,
        factory.main_menu_view(
            RenderContext(lang=fallback), message=CommonMessages.UNEXPECTED_ERROR.rich(lang=fallback)
        ),
    )


@pytest.mark.parametrize(
    "build_surface",
    [build_group_message_context, lambda app: build_membership_context(app, Chat.PRIVATE)],
    ids=["group_message", "bot_chat_membership_change"],
)
async def test_pending_deletion_without_a_bot_chat_message_sends_nothing(
    build_surface: Callable[[StubMitupApp], StubMitupContext], app: StubMitupApp, mock_session: MockDbSession
):
    context = build_surface(app)

    outcome = await error_handler.handler(context, UserPendingDeletion(DEFAULT_USER_ID, "en"), Env.PROD)

    assert outcome == HANDLED_OUTCOME
    assert called_api_methods(context) == set()


async def test_pending_deletion_alerts_a_tap_on_a_group_card(app: StubMitupApp, mock_session: MockDbSession):
    context = build_card_context(app, Chat.GROUP)

    await error_handler.handler(context, UserPendingDeletion(DEFAULT_USER_ID, "es"), Env.PROD)

    context.api.assert_answer_callback_query_called(
        context.telegram_update, text=PrivacyMessages.PENDING_DELETION_ALERT.text(lang="es"), show_alert=True
    )
    assert called_api_methods(context) == {"answer_callback_query"}


@pytest.mark.parametrize(
    "build_surface, allowed_calls",
    [
        pytest.param(lambda app: build_card_context(app, Chat.GROUP), {"answer_callback_query"}, id="group_card"),
        pytest.param(build_inline_card_context, {"answer_callback_query"}, id="inline_card"),
        pytest.param(build_inline_context, {"answer_inline_query"}, id="inline_query"),
        pytest.param(build_group_message_context, set(), id="group_message"),
    ],
)
async def test_meeting_rejection_outside_the_bot_chat_is_a_fault_that_leaves_the_chat_untouched(
    build_surface: Callable[[StubMitupApp], StubMitupContext],
    allowed_calls: set[str],
    app: StubMitupApp,
    mock_session: MockDbSession,
):
    """A bot-chat rejection off the bot chat means the path skipped `guards.shared_meeting`."""
    context = build_surface(app)
    error = MeetingNotOwnedError(meeting_id=7, action="Edit title", user_db_id=1, lang="en")

    with capture_logs() as logs:
        outcome = await error_handler.handler(context, error, Env.PROD)

    assert outcome == FaultOutcome(1, {"error_type": "mitup_bot.exceptions.MeetingNotOwnedError"})
    assert called_api_methods(context) == allowed_calls
    faults = [entry for entry in logs if entry["event"] == "An error occurred while handling the update"]
    assert len(faults) == 1
    assert faults[0]["error_type"] == "mitup_bot.exceptions.MeetingNotOwnedError"
    assert not [entry for entry in logs if entry["event"] == "Rejected meeting action"]


@pytest.mark.parametrize(
    "build_surface, error, error_type, failing_answer",
    [
        pytest.param(
            lambda app: build_card_context(app, Chat.GROUP),
            TimedOut(),
            "telegram.error.TimedOut",
            "answer_callback_query",
            id="group_card",
        ),
        pytest.param(
            build_inline_context, TimedOut(), "telegram.error.TimedOut", "answer_inline_query", id="inline_query"
        ),
        pytest.param(
            lambda app: build_card_context(app, Chat.GROUP),
            MeetingNotOwnedError(meeting_id=7, action="Edit title", user_db_id=1, lang="en"),
            "mitup_bot.exceptions.MeetingNotOwnedError",
            "answer_callback_query",
            id="group_card_meeting_rejection",
        ),
    ],
)
async def test_undeliverable_answer_outside_the_bot_chat_is_logged_and_swallowed(
    build_surface: Callable[[StubMitupApp], StubMitupContext],
    error: Exception,
    error_type: str,
    failing_answer: str,
    app: StubMitupApp,
    mock_session: MockDbSession,
):
    context = build_surface(app)
    context.api.mock_method(failing_answer).side_effect = TelegramError("answer failed")

    with capture_logs() as logs:
        outcome = await error_handler.handler(context, error, Env.PROD)

    assert outcome == FaultOutcome(1, {"error_type": error_type})
    warnings = [entry for entry in logs if entry["log_level"] == "warning"]
    assert [warning["reason"] for warning in warnings] == ["error_notice_undeliverable"]


async def test_alert_outside_the_bot_chat_falls_back_to_the_client_language_when_the_db_is_down(
    app: StubMitupApp, monkeypatch: pytest.MonkeyPatch
):
    async def unreachable_database(update: Update | None) -> str | None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(error_handler, "stored_lang", unreachable_database)
    update = create_update(
        UpdateRequest(callback_query=True, language_code="es"), tg_chat=Chat(id=DEFAULT_CHAT_ID, type=Chat.GROUP)
    )
    context = build_context(update, app)

    with capture_logs() as logs:
        await error_handler.handler(context, TimedOut(), Env.PROD)

    context.api.assert_answer_callback_query_called(
        update, text=CommonMessages.UNEXPECTED_ERROR_ALERT.text(lang="es"), show_alert=True
    )
    warnings = [entry for entry in logs if entry["log_level"] == "warning"]
    assert [warning["reason"] for warning in warnings] == ["stored_lang_unreadable"]


DATABASE_DOWN = OperationalError("SELECT 1", {}, Exception("connection refused"))


@pytest.fixture
def account_lookup(monkeypatch: pytest.MonkeyPatch) -> mock.AsyncMock:
    """The account lookup, failing as it does while the database is down."""
    lookup = mock.AsyncMock(side_effect=DATABASE_DOWN)
    monkeypatch.setattr(error_handler, "stored_caller", lookup)
    return lookup


@pytest.mark.parametrize(
    "error, error_type",
    [
        (DATABASE_DOWN, "sqlalchemy.exc.OperationalError"),
        (PoolTimeoutError("QueuePool limit reached"), "sqlalchemy.exc.TimeoutError"),
    ],
    ids=["unreachable", "no_free_connection"],
)
@pytest.mark.parametrize("chat_type", [Chat.PRIVATE, Chat.GROUP])
async def test_a_tap_while_the_database_is_down_gets_the_alert_without_asking_it_again(
    chat_type: str, error: Exception, error_type: str, app: StubMitupApp, account_lookup: mock.AsyncMock
):
    update = create_update(
        UpdateRequest(callback_query=True, language_code="es"), tg_chat=Chat(id=DEFAULT_CHAT_ID, type=chat_type)
    )
    context = build_context(update, app)

    outcome = await error_handler.handler(context, error, Env.PROD)

    context.api.assert_answer_callback_query_called(
        update, text=CommonMessages.UNEXPECTED_ERROR_ALERT.text(lang="es"), show_alert=True
    )
    assert called_api_methods(context) == {"answer_callback_query"}
    account_lookup.assert_not_awaited()
    assert outcome == FaultOutcome(1, {"error_type": error_type}, keeps_flow=True)


async def test_a_message_while_the_database_is_down_gets_a_plain_reply(
    app: StubMitupApp, account_lookup: mock.AsyncMock
):
    update = create_update(UpdateRequest(message=True, language_code="es"))
    context = build_context(update, app)

    await error_handler.handler(context, DATABASE_DOWN, Env.PROD)

    context.api.assert_send_message_called(update, CommonMessages.UNEXPECTED_ERROR_ALERT.rich(lang="es"))
    assert called_api_methods(context) == {"send_message"}
    account_lookup.assert_not_awaited()


@pytest.mark.parametrize(
    "build_surface, answered_with",
    [(build_callback_context, "answer_callback_query"), (build_message_context, "send_message")],
    ids=["tap", "message"],
)
async def test_another_error_while_the_database_is_down_is_still_answered(
    build_surface: Callable[[StubMitupApp], StubMitupContext],
    answered_with: str,
    app: StubMitupApp,
    account_lookup: mock.AsyncMock,
):
    context = build_surface(app)

    outcome = await error_handler.handler(context, TimedOut(), Env.PROD)

    assert called_api_methods(context) == {answered_with}
    assert outcome == TIMED_OUT_OUTCOME


@pytest.mark.parametrize("build_surface, allowed_calls", SURFACES_OUTSIDE_THE_BOT_CHAT)
async def test_the_database_being_down_leaves_every_other_chat_untouched(
    build_surface: Callable[[StubMitupApp], StubMitupContext],
    allowed_calls: set[str],
    app: StubMitupApp,
    account_lookup: mock.AsyncMock,
):
    context = build_surface(app)

    await error_handler.handler(context, DATABASE_DOWN, Env.PROD)

    assert called_api_methods(context) == allowed_calls


@pytest.mark.parametrize(
    "state, keeps_flow",
    [
        (db.WriteState(db.WritePhase.BODY, committed=False), True),
        (db.WriteState(db.WritePhase.POST_COMMIT_FAN_OUT, committed=True), False),
    ],
    ids=["rolled_back", "landed"],
)
async def test_a_write_that_landed_before_the_database_went_down_ends_its_flow(
    state: db.WriteState,
    keeps_flow: bool,
    app: StubMitupApp,
    account_lookup: mock.AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(db, "current_write_state", lambda: state)

    outcome = await error_handler.handler(build_callback_context(app), DATABASE_DOWN, Env.PROD)

    assert outcome.keeps_flow is keeps_flow


async def test_user_not_found_on_a_bot_chat_membership_change_faults_and_sends_nothing(
    app: StubMitupApp, mock_session: MockDbSession
):
    """A membership change carries no message to answer, so the missing-account notice is not sent."""
    context = build_membership_context(app, Chat.PRIVATE)

    with capture_logs() as logs:
        outcome = await error_handler.handler(context, UserNotFound(DEFAULT_USER_ID), Env.PROD)

    assert outcome == UNGUARDED_SURFACE_OUTCOME
    assert called_api_methods(context) == set()
    assert not [entry for entry in logs if entry["event"] == ACCOUNT_NOT_FOUND_LOG_EVENT]


# --- Context loss handling ---


async def test_context_lost_notifies_user_and_emits_dedicated_metric(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    """A lost-context error is an expected state, not a fault: the user is redirected to the main menu
    with the context-lost note, the dedicated CONTEXT_LOST metric fires, and no FAULT is emitted."""
    # No user registered -> resolve_lang falls back to the project default language.
    error = ContextPropertyNotSetError("User data 'meeting_id' requested but not set")

    await error_handler.handler(context, error, Env.PROD)
    await context.metrics.flush()

    metrics.assert_emitted(name=MetricKey.CONTEXT_LOST, value=1, times=1)
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)

    fallback = TranslationEngine.FALLBACK_LANG
    expected_view = factory.main_menu_view(
        RenderContext(lang=fallback), message=CommonMessages.CONTEXT_LOST.rich(lang=fallback)
    )
    context.api.assert_send_message_called(context.telegram_update, expected_view)


async def test_context_lost_uses_resolved_user_language(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    """The context-lost note renders in the effective user's language when they exist in the DB."""
    user = create_user(id=1, tg_user_id=123, settings=create_settings(language="es"))
    mock_session.add_user(user)

    await error_handler.handler(
        context, ContextPropertyNotSetError("User data 'meeting_id' requested but not set"), Env.PROD
    )
    await context.metrics.flush()

    expected_view = factory.main_menu_view(
        RenderContext(lang="es"), message=CommonMessages.CONTEXT_LOST.rich(lang="es")
    )
    context.api.assert_send_message_called(context.telegram_update, expected_view)


async def test_context_lost_logs_at_warning_without_fault_line(context: StubMitupContext):
    """Context loss is logged as a warning and never produces the generic fault log line."""
    error = ContextPropertyNotSetError("User data 'meeting_id' requested but not set")

    with capture_logs() as logs:
        await error_handler.handler(context, error, Env.PROD)

    event = "Conversation context was lost while handling the update"
    warning_logs = [entry for entry in logs if entry["event"] == event]
    assert len(warning_logs) == 1
    assert warning_logs[0]["log_level"] == "warning"
    assert warning_logs[0]["exc_info"] is error
    assert not [entry for entry in logs if entry["event"] == "An error occurred while handling the update"]


async def test_resolve_lang_returns_user_lang_when_user_exists(update: Update, mock_session: MockDbSession):
    user = create_user(id=1, tg_user_id=123, settings=create_settings(language="es"))
    mock_session.add_user(user)

    lang = await error_handler.resolve_lang(update)

    assert lang == "es"


async def test_resolve_lang_falls_back_when_update_is_none(mock_session: MockDbSession):
    lang = await error_handler.resolve_lang(None)

    assert lang == TranslationEngine.FALLBACK_LANG


async def test_resolve_lang_falls_back_when_no_effective_user(mock_session: MockDbSession):
    # An empty update has no effective_user.
    update = create_update(UpdateRequest(user=False, chat=False, message=False))

    lang = await error_handler.resolve_lang(update)

    assert lang == TranslationEngine.FALLBACK_LANG


async def test_resolve_lang_falls_back_when_user_not_in_db(update: Update, mock_session: MockDbSession):
    # Do not register any user so the DB lookup returns None.
    lang = await error_handler.resolve_lang(update)

    assert lang == TranslationEngine.FALLBACK_LANG


async def test_notify_guard_error_callback_query_answers_then_sends(app: StubMitupApp, mock_session: MockDbSession):
    """A callback-query update is acknowledged with an empty answer before the fresh message is sent."""
    context = build_callback_context(app)

    await error_handler.notify_guard_error(context)

    update = context.telegram_update
    # No user registered -> the notification falls back to the project default language.
    fallback = TranslationEngine.FALLBACK_LANG
    context.api.assert_answer_callback_query_called(update, text="", show_alert=False)
    expected_view = factory.main_menu_view(
        RenderContext(lang=fallback), message=CommonMessages.UNEXPECTED_ERROR.rich(lang=fallback)
    )
    context.api.assert_send_message_called(update, expected_view)


async def test_notify_guard_error_message_update_only_sends(app: StubMitupApp, mock_session: MockDbSession):
    """A plain message update has no callback query to answer, only the message is sent."""
    context = build_message_context(app)

    await error_handler.notify_guard_error(context)

    context.api.assert_method_just_called("answer_callback_query", times=0)
    context.api.assert_method_just_called("send_message", times=1)


async def test_notify_guard_error_returns_early_when_no_update(app: StubMitupApp, mock_session: MockDbSession):
    """When the context has no telegram update, notify_guard_error is a no-op (no send, no raise)."""
    context = build_message_context(app)
    # telegram_update is typed Update, but production reads it as Update | None and short-circuits on
    # None. Forcing None here is the only way to exercise that branch; it is an intentional test-only
    # violation, not a ty false positive, so it is exempted from requiring a tracking issue.
    context.telegram_update = None  # ty: ignore[invalid-assignment]  # nolink: intentional — exercising the None short-circuit branch

    await error_handler.notify_guard_error(context)

    context.api.assert_method_just_called("send_message", times=0)
    context.api.assert_method_just_called("answer_callback_query", times=0)


@pytest.mark.parametrize(
    "raised",
    [
        TelegramError("send failed"),
        EffectiveChatNotSet(create_update(UpdateRequest(message=True))),
        RuntimeError("unexpected internal failure"),
    ],
)
async def test_notify_guard_error_suppresses_send_failures(
    app: StubMitupApp, mock_session: MockDbSession, raised: Exception
):
    """notify_guard_error swallows ALL exceptions during delivery, not just TelegramError/GuardError."""
    context = build_message_context(app)
    context.api.mock_method("send_message").side_effect = raised

    # Must not raise a second exception.
    await error_handler.notify_guard_error(context)


@pytest.mark.parametrize(
    "raised",
    [
        TelegramError("callback ack failed"),
        RuntimeError("unexpected internal failure in callback ack"),
    ],
)
async def test_notify_guard_error_suppresses_callback_ack_failures(
    app: StubMitupApp, mock_session: MockDbSession, raised: Exception
):
    """notify_guard_error swallows exceptions raised while acknowledging a callback query."""
    context = build_callback_context(app)
    context.api.mock_method("answer_callback_query").side_effect = raised

    # Must not raise a second exception.
    await error_handler.notify_guard_error(context)


async def test_successful_callback_emits_fault_zero_without_notification(
    context: StubMitupContext, mock_session: MockDbSession, metrics: MetricAssertions
):
    """Regression: the real callback_with_metrics success path emits global FAULT=0 and never notifies.

    This drives the actual registry wrapper (not a hand-emitted metric) with a non-raising callback,
    proving the guard-error notification branch is only reached on failure.
    """
    handler_was_called = False

    async def successful_callback(update: Update, ctx: StubMitupContext):
        nonlocal handler_was_called
        handler_was_called = True

    wrapped = callback_with_metrics(MainMenuHandlerId.MAIN_MENU_CALLBACK, "Callback", successful_callback, Env.PROD)
    await wrapped(context.telegram_update, context)

    assert handler_was_called
    # callback_with_metrics emits a single dimensionless FAULT=0 on the success path.
    metrics.assert_emitted(name=MetricKey.FAULT, value=0, times=1)
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)
    # The guard-error branch is never reached, so no notification is sent.
    context.api.assert_send_message_not_called()
    context.api.assert_method_just_called("answer_callback_query", times=0)


# --- The MEMBER→LEFT flip ---

INACTIVE_USER_LINES: list[tuple[UserStatus | None, str, str, str]] = [
    (UserStatus.MEMBER, "User status changed", "info", "interaction_unreachable"),
    (UserStatus.JOINED_ONLY, "Skipped marking user inactive", "info", "already_inactive"),
    (None, "Could not mark an unknown user inactive", "warning", "user_row_not_found"),
]


@pytest.mark.parametrize(
    "status, event, level, reason", INACTIVE_USER_LINES, ids=["transitioned", "not-a-member", "no-row"]
)
async def test_every_inactive_user_outcome_is_recorded(
    status: UserStatus | None,
    event: str,
    level: str,
    reason: str,
    context: StubMitupContext,
    mock_session: MockDbSession,
):
    """The flip is what the purge job later acts on and the row is eventually hard-deleted, so
    the line is the only surviving evidence — including for the two outcomes that flip nothing."""
    if status is not None:
        mock_session.add_object(create_user(id=42, tg_user_id=777, status=status), query_field="tg_user_id")

    with capture_logs() as logs:
        await error_handler.handler(
            context,
            InactiveUserInteraction(777, private=True, reason=UnreachableCallerReason.BOT_BLOCKED_BY_USER),
            Env.DEV,
        )

    lines = [entry for entry in logs if entry["event"] == event]
    assert len(lines) == 1
    assert lines[0]["log_level"] == level
    assert lines[0]["reason"] == reason
    assert lines[0]["tg_user_id"] == 777


async def test_the_transition_line_names_both_statuses(context: StubMitupContext, mock_session: MockDbSession):
    """The event name is shared with every other producer of MEMBER→LEFT, so one filter finds
    them all and the statuses say which way this one went."""
    mock_session.add_object(create_user(id=42, tg_user_id=777, status=UserStatus.MEMBER), query_field="tg_user_id")

    with capture_logs() as logs:
        await error_handler.handler(
            context,
            InactiveUserInteraction(777, private=True, reason=UnreachableCallerReason.BOT_BLOCKED_BY_USER),
            Env.DEV,
        )

    transitions = [entry for entry in logs if entry["event"] == "User status changed"]
    assert transitions[0]["previous_status"] == "member"
    assert transitions[0]["status"] == "left"


# --- The write phase on the fault line ---


@pytest.mark.parametrize(
    "state, expected",
    [
        (None, {}),
        (db.WriteState(db.WritePhase.BODY, committed=False), {"phase": "body", "committed": False}),
        (
            db.WriteState(db.WritePhase.POST_COMMIT_FAN_OUT, committed=True),
            {"phase": "post_commit_fan_out", "committed": True},
        ),
    ],
    ids=["read-only", "in-transaction", "after-commit"],
)
def test_write_phase_fields(state: db.WriteState | None, expected: dict[str, object]):
    """`committed` is what separates "the user's action failed" from "it landed and the render
    is stale" — without it the same line reads as failure for both."""
    assert error_handler.write_phase_fields(state) == expected
