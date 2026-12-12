import logging
from collections.abc import Callable
from contextlib import suppress
from enum import Enum, auto
from typing import Any, cast
from unittest import mock

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel.ext.asyncio.session import AsyncSession
from structlog.contextvars import merge_contextvars
from structlog.testing import capture_logs
from telegram import CallbackQuery, Chat, Message, Update
from telegram import User as TgUser
from telegram.error import BadRequest, TimedOut
from telegram.ext import (
    ApplicationBuilder,
    ApplicationHandlerStop,
    BaseHandler,
    CallbackQueryHandler,
    CommandHandler,
    ConversationHandler,
    MessageHandler,
)
from telegram.ext.filters import PHOTO, TEXT, BaseFilter

from mitup_bot import db
from mitup_bot.api_wrapper import build_api
from mitup_bot.callback_data import CallbackData
from mitup_bot.config import Env
from mitup_bot.custom_context import BOT_CONFIG_KEY, MitupContext
from mitup_bot.exceptions import (
    ContextPropertyNotSetError,
    HandlerNotRegistered,
    HandlerRegisteredError,
    UnboundCallbackError,
)
from mitup_bot.handler_id import HandlerId
from mitup_bot.handlers import HandlersRegistry
from mitup_bot.handlers.edit_settings.enums import ConversationSettingsState
from mitup_bot.handlers.inline_query.enums import InlineQueryId
from mitup_bot.handlers.meeting.enums import MeetingHandlerId
from mitup_bot.handlers.private_chat import answer_outside_private_chat
from mitup_bot.handlers.registry import (
    HandlerWrapper,
    UnhandledHandlerId,
    callback_query_fallback,
    callback_with_metrics,
    process_update_error,
)
from mitup_bot.keyboards import ButtonConfig
from mitup_bot.models.users import UserStatus
from mitup_bot.monitoring import MetricsClient, MetricUnit
from mitup_bot.monitoring.metric_keys import MetricKey
from mitup_bot.translations import TranslationEngine
from mitup_bot.update_trace import UPDATE_TRACE, UpdateTrace
from mitup_bot.utils import callbacks as cb
from mitup_bot.utils.messages import ButtonMessages, CommonMessages
from mitup_bot.views import MitupView, RenderContext, factory
from tests.helpers import (
    AnyFloat,
    MockApi,
    StubMitupApp,
    StubMitupContext,
    UpdateRequest,
    build_context,
    create_bot_config,
    create_member,
    log_record,
    make_test_metrics_client,
    rich_call,
)
from tests.helpers.constants import (
    DEFAULT_CHAT_ID,
    DEFAULT_MESSAGE_ID,
    DEFAULT_TEST_DATE,
    DEFAULT_TG_USER_PARAMS,
    DEFAULT_USER_ID,
)
from tests.helpers.fixtures import create_update
from tests.helpers.monitoring import MetricAssertions
from tests.helpers.stub_db import MockDbSession  # sourcery skip: dont-import-test-modules


class ClearableRegistry(HandlersRegistry):
    handlers: dict[HandlerId, HandlerWrapper] = {}

    @classmethod
    def clear(cls):
        cls.handlers = {}


class HandlerTestId(HandlerId):
    BINDABLE = auto()
    NOT_BINDABLE = auto()
    ENTRY_POINT = auto()
    SOME_COMMAND = auto()


class ConversationStates(Enum):
    STATE_ONE = auto()


def test_registry_has_handlers():
    assert len(HandlersRegistry.handlers) > 0


def test_handlers_registered_when_bound_to_app():
    # Given some application
    app = ApplicationBuilder().token("AAA").build()

    # With no handlers to begin with
    assert len(app.handlers) == 0

    # When we bind it with the registry
    HandlersRegistry.bind(app)

    # The app now has those handlers
    assert len(app.handlers) > 0


def test_bind_reports_what_it_bound_rather_than_one_line_per_handler():
    """~90 near-identical per-handler lines bury the rest of startup, and none of them is what an
    operator checks: a missing registration shows up in the aggregate."""
    app = ApplicationBuilder().token("AAA").build()

    with capture_logs() as logs:
        HandlersRegistry.bind(app)

    assert all(entry["log_level"] == "debug" for entry in logs if entry["event"] == "Binding handler to application")
    summary = next(entry for entry in logs if entry["event"] == "Bound handlers to the application")
    bound_handlers = [handler for handler_list in app.handlers.values() for handler in handler_list]
    # The fallback is appended after the summary, so the count is one short of what the app carries.
    assert summary["handlers_bound"] == len(bound_handlers) - 1
    assert summary["conversation_handlers"] == sum(
        1 for handler in bound_handlers if isinstance(handler, ConversationHandler)
    )
    assert summary["groups"] == sorted(app.handlers)


def test_only_bindable_handlers_are_registered():
    @ClearableRegistry.register_command(HandlerTestId.NOT_BINDABLE, bindable=False)
    async def command_not_bindable(update: Update, context: StubMitupContext):
        return "Done!"

    @ClearableRegistry.register_command(HandlerTestId.BINDABLE, bindable=True)
    async def command_bindable(update: Update, context: StubMitupContext):
        return "Done!"

    app = ApplicationBuilder().token("AAA").build()
    ClearableRegistry.bind(app)
    command_handlers = [
        next(iter(handler.commands))
        for handler_list in app.handlers.values()
        for handler in handler_list
        if isinstance(handler, CommandHandler)
    ]

    assert "bindable" in command_handlers
    assert "not_bindable" not in command_handlers
    assert HandlerTestId.NOT_BINDABLE in ClearableRegistry.handlers
    assert HandlerTestId.BINDABLE in ClearableRegistry.handlers
    ClearableRegistry.clear()


@pytest.mark.parametrize(
    "command_names",
    [("name", "name"), ("name", "other_name")],
    ids=["with_same_name", "with_different_name"],
)
def test_cannot_register_same_command_twice(command_names: tuple[str, str]):
    @ClearableRegistry.register_command(HandlerTestId.BINDABLE, bindable=True, command=command_names[0])
    async def command(update: Update, context: StubMitupContext):
        return "Done!"

    with pytest.raises(HandlerRegisteredError):

        @ClearableRegistry.register_command(HandlerTestId.BINDABLE, bindable=True, command=command_names[1])
        async def another_command(update: Update, context: StubMitupContext):
            return "Done!"

    ClearableRegistry.clear()


@pytest.mark.parametrize(
    "filters",
    [(TEXT, TEXT), (TEXT, PHOTO)],
    ids=["with_same_filter", "with_different_filter"],
)
def test_cannot_register_same_message_twice(filters: tuple[BaseFilter, BaseFilter]):
    @ClearableRegistry.register_message(HandlerTestId.BINDABLE, filters=filters[0])
    async def message(update: Update, context: StubMitupContext):
        return "Done!"

    with pytest.raises(HandlerRegisteredError):

        @ClearableRegistry.register_message(HandlerTestId.BINDABLE, bindable=True, filters=filters[1])
        async def another_message(update: Update, context: StubMitupContext):
            return "Done!"

    ClearableRegistry.clear()


@pytest.mark.parametrize(
    "cbs",
    [(cb.SETTINGS, cb.SETTINGS), (cb.SETTINGS, cb.MAIN_MENU)],
    ids=["with_same_cb_data", "with_different_cb_data"],
)
def test_cannot_register_same_callback_query_twice(cbs: tuple[CallbackData, CallbackData]):
    @ClearableRegistry.register_callback_query(HandlerTestId.BINDABLE, callback_data=cbs[0])
    async def message(update: Update, context: StubMitupContext):
        return "Done!"

    with pytest.raises(HandlerRegisteredError):

        @ClearableRegistry.register_callback_query(HandlerTestId.BINDABLE, callback_data=cbs[1])
        async def another_message(update: Update, context: StubMitupContext):
            return "Done!"

    ClearableRegistry.clear()


def test_cannot_register_same_conversation_twice():
    @ClearableRegistry.register_command(HandlerTestId.SOME_COMMAND)
    async def command_something(update: Update, context: StubMitupContext):
        pass

    ClearableRegistry.register_conversation_handler(
        HandlerTestId.BINDABLE, entry_points_handler_names=[], states={}, fallbacks=[]
    )

    with pytest.raises(HandlerRegisteredError):
        ClearableRegistry.register_conversation_handler(
            HandlerTestId.BINDABLE, entry_points_handler_names=[], states={}, fallbacks=[]
        )

    ClearableRegistry.clear()


UNBOUND_CALLBACK = CallbackData(action="ghost", entity="button")


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=UNBOUND_CALLBACK.with_id(3))], indirect=True)
async def test_an_unmatched_callback_names_the_data_that_matched_nothing(
    update: Update,
    app: StubMitupApp,
    metrics_client: MetricsClient,
):
    """The data is the only evidence of which button — or which forged payload — reached the
    fallback, and the Bot API bounds it to 64 bytes, so the exception message carries it."""
    context = build_context(update, app, metrics=metrics_client)
    assert update.callback_query is not None

    with pytest.raises(UnboundCallbackError) as raised:
        await callback_query_fallback(update, context)

    assert str(raised.value) == f"Callback data {update.callback_query.data!r} matched no registered handler"
    # The fallback speaks to Telegram not at all; whatever the user sees is the error handler's.
    context.bot.answer_callback_query.assert_not_called()


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=UNBOUND_CALLBACK.with_id(3))], indirect=True)
async def test_an_unmatched_callback_closes_the_invocation_as_a_fault(
    update: Update,
    app: StubMitupApp,
    mock_session: MockDbSession,
    metrics_client: MetricsClient,
    metrics: MetricAssertions,
):
    """Every shipped button has a handler, so an unmatched callback is a defect of ours or a forged
    payload — not a feature the user should be told to wait for. Driven through the wrapper it is
    indistinguishable from any other fault: one Fault=1 sample naming the class, the correlated
    error line, and the generic redirect.

    `mock_session` backs the language lookup the error handler makes while building that redirect.
    """
    context = build_context(update, app, metrics=metrics_client)
    wrapped = callback_with_metrics(
        UnhandledHandlerId.CALLBACK_QUERY_FALLBACK, "Callback", callback_query_fallback, Env.PROD
    )

    with capture_logs(processors=[merge_contextvars]) as logs, suppress(ApplicationHandlerStop):
        await wrapped(update, context)
    await context.flush_metrics()

    metrics.assert_emitted(
        name=MetricKey.FAULT,
        value=1,
        times=1,
        properties={"error_type": "mitup_bot.exceptions.UnboundCallbackError"},
    )

    faults = [entry for entry in logs if entry["event"] == "An error occurred while handling the update"]
    assert len(faults) == 1
    assert faults[0]["log_level"] == "error"
    assert faults[0]["error_type"] == "mitup_bot.exceptions.UnboundCallbackError"
    assert faults[0]["update_id"] == update.update_id
    assert isinstance(faults[0]["exc_info"], UnboundCallbackError)

    fallback_lang = TranslationEngine.FALLBACK_LANG
    expected_view = factory.main_menu_view(
        RenderContext(lang=fallback_lang), message=CommonMessages.UNEXPECTED_ERROR.rich(lang=fallback_lang)
    )
    context.api.assert_send_message_called(update, expected_view)


def test_bind_registers_fallback_through_metrics_wrapper():
    """The catch-all fallback must go through callback_with_metrics so unmatched interactions
    emit Fault/Time and get their buffered metrics flushed like every registered handler."""
    app = ApplicationBuilder().token("AAA").build()
    HandlersRegistry.bind(app)

    fallback_handler = app.handlers[0][-1]
    wrapped_callback = cast(Any, fallback_handler.callback)
    assert wrapped_callback is not callback_query_fallback
    assert wrapped_callback.__qualname__.startswith("callback_with_metrics")


# ---------------------------------------------------------------------------
# Buttons rendered by the bot Mitup replaced
# ---------------------------------------------------------------------------

# The payload shapes the previous bot put on a button: a JSON object of exactly
# {"c": controller, "d": "action:data"} or {"controller": controller, "data": "action:data"}, and the
# bare marker its calendar used for blank cells.
LEGACY_MENU_BUTTON = '{"c": "mm", "d": "main_menu:data"}'
OLDEST_LEGACY_MENU_BUTTON = '{"controller":"main_menu","data":"show_meetups:0"}'
LEGACY_BLANK_CALENDAR_CELL = "nothing"

LEGACY_PAYLOADS = [
    pytest.param(LEGACY_MENU_BUTTON, id="short_keys_payload"),
    pytest.param(OLDEST_LEGACY_MENU_BUTTON, id="long_keys_payload"),
    pytest.param(LEGACY_BLANK_CALENDAR_CELL, id="blank_calendar_cell"),
]

NON_LEGACY_PAYLOADS = [
    pytest.param('{"c": "mm", "d": ', id="malformed_json"),
    pytest.param('{"c": "mm", "d": "main_menu:data", "x": "1"}', id="one_key_too_many"),
    pytest.param('{"c": "mm"}', id="one_key_too_few"),
    pytest.param('{"c": "mm", "d": 3}', id="value_that_is_not_a_string"),
    pytest.param('{"controller": "main_menu", "data": "show_meetups:0", "x": "1"}', id="long_keys_one_too_many"),
    pytest.param('{"controller": "main_menu"}', id="long_keys_one_too_few"),
    pytest.param('{"controller": "main_menu", "data": 0}', id="long_keys_value_that_is_not_a_string"),
    pytest.param('{"controller": "main_menu", "d": "show_meetups:0"}', id="keys_mixed_from_both_shapes"),
    pytest.param('["c", "d"]', id="json_that_is_not_an_object"),
    pytest.param("nothing at all", id="near_miss_on_the_blank_cell_marker"),
    pytest.param(str(UNBOUND_CALLBACK.with_id(3)), id="current_format_bound_to_no_handler"),
]

DATABASE_DOWN = OperationalError("SELECT 1", {}, Exception("connection refused"))

WRAPPED_FALLBACK = callback_with_metrics(
    UnhandledHandlerId.CALLBACK_QUERY_FALLBACK, "Callback", callback_query_fallback, Env.PROD
)


def legacy_callback_update(data: str, chat_type: str = Chat.PRIVATE, language_code: str | None = None) -> Update:
    """A tap on a button carrying raw `data`, on a message sitting in a chat of `chat_type`.

    `UpdateRequest` renders callback data through `CallbackData`, which cannot express the legacy
    wire format at all — being unreachable from it is what makes that format recognisable — so this
    update is assembled directly.
    """
    tg_user = TgUser(**DEFAULT_TG_USER_PARAMS, language_code=language_code)
    chat = Chat(id=DEFAULT_CHAT_ID, type=chat_type)
    message = Message(DEFAULT_MESSAGE_ID, date=DEFAULT_TEST_DATE, chat=chat, from_user=tg_user, text="")
    return Update(
        DEFAULT_MESSAGE_ID,
        callback_query=CallbackQuery(
            id=str(DEFAULT_MESSAGE_ID), from_user=tg_user, data=data, chat_instance="someinstance", message=message
        ),
    )


def old_version_notice(lang: str) -> MitupView:
    """The screen a legacy tap in the bot's own chat is expected to leave behind.

    The keyboard is spelled out rather than built through the view helper the code uses, so the test
    pins that the notice carries the main-menu row and nothing else.
    """
    return MitupView(
        message=CommonMessages.OLD_VERSION_MESSAGE.rich(lang=lang),
        menu=[[ButtonConfig(text=ButtonMessages.MAIN_MENU.back(lang=lang), callback_data=cb.MAIN_MENU)]],
    )


@pytest.mark.parametrize("data", LEGACY_PAYLOADS)
async def test_a_legacy_button_in_the_bot_chat_is_replaced_by_the_old_version_notice(
    data: str,
    app: StubMitupApp,
    mock_session: MockDbSession,
    metrics_client: MetricsClient,
    metrics: MetricAssertions,
):
    """Users still hold messages the previous bot sent, and every button on them is dead. The tap is
    a real interaction rather than a defect of ours, so the message becomes the notice saying so,
    carrying the one button that still works, and the invocation closes as a completed one.

    `mock_session` backs the language lookup made while building that screen.
    """
    update = legacy_callback_update(data)
    context = build_context(update, app, metrics=metrics_client)

    await WRAPPED_FALLBACK(update, context)
    await context.flush_metrics()

    context.api.assert_edit_message_called(update, old_version_notice(TranslationEngine.FALLBACK_LANG))
    # Answered with no text: the screen underneath carries the whole message, and the empty answer is
    # only what clears the pressed button's spinner.
    context.api.assert_answer_callback_query_called(update, text="", show_alert=False)
    metrics.assert_emitted(name=MetricKey.FAULT, value=0, times=1)


async def test_a_legacy_notice_replaces_the_screen_when_the_tap_answer_is_refused(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient
):
    """The notice is what the caller is left with, so a refused answer must not take it along."""
    update = legacy_callback_update(LEGACY_MENU_BUTTON)
    context = build_context(update, app, metrics=metrics_client)
    context.api.mock_method("answer_callback_query").side_effect = BadRequest("Query is too old")

    await WRAPPED_FALLBACK(update, context)

    context.api.assert_edit_message_called(update, old_version_notice(TranslationEngine.FALLBACK_LANG))


async def test_a_legacy_button_tapped_outside_the_bot_chat_is_answered_with_an_alert(
    app: StubMitupApp,
    mock_session: MockDbSession,
    metrics_client: MetricsClient,
    metrics: MetricAssertions,
):
    """The old bot could leave cards in group chats, where the message belongs to a conversation that
    is not the bot's: the notice goes to the caller alone as an alert and the card is left standing.
    """
    update = legacy_callback_update(LEGACY_MENU_BUTTON, chat_type=Chat.GROUP)
    context = build_context(update, app, metrics=metrics_client)

    await WRAPPED_FALLBACK(update, context)
    await context.flush_metrics()

    context.api.assert_answer_callback_query_called(
        update,
        text=CommonMessages.OLD_VERSION_MESSAGE.text(lang=TranslationEngine.FALLBACK_LANG),
        show_alert=True,
    )
    context.api.assert_method_just_called("edit_message", times=0)
    metrics.assert_emitted(name=MetricKey.FAULT, value=0, times=1)


async def test_the_answered_legacy_tap_is_recorded_once_without_repeating_the_payload(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient
):
    """One constant-event line says a legacy tap was answered. The payload rides the exit line the
    wrapper writes for every invocation, so carrying it here too would report it twice."""
    update = legacy_callback_update(LEGACY_MENU_BUTTON)
    context = build_context(update, app, metrics=metrics_client)

    with capture_logs(processors=[merge_contextvars]) as logs:
        await WRAPPED_FALLBACK(update, context)

    answered = [entry for entry in logs if entry["event"] == "Answered a legacy bot callback"]
    assert len(answered) == 1
    assert answered[0]["log_level"] == "info"
    assert answered[0]["update_id"] == update.update_id
    assert "callback_data" not in answered[0]
    assert [entry for entry in logs if entry["event"] == "An error occurred while handling the update"] == []


@pytest.mark.parametrize("data", NON_LEGACY_PAYLOADS)
async def test_data_the_old_bot_never_minted_still_fails_the_invocation(
    data: str, app: StubMitupApp, metrics_client: MetricsClient
):
    """The legacy key set is matched exactly so that recognising the old format cannot swallow a
    genuinely unbound button: near-miss JSON and current-format data alike keep faulting."""
    update = legacy_callback_update(data)
    context = build_context(update, app, metrics=metrics_client)

    with pytest.raises(UnboundCallbackError):
        await callback_query_fallback(update, context)

    context.api.assert_method_just_called("edit_message", times=0)


async def test_a_notice_that_cannot_be_delivered_never_becomes_a_fault(
    app: StubMitupApp,
    mock_session: MockDbSession,
    metrics_client: MetricsClient,
    metrics: MetricAssertions,
):
    """The tapped message can be years old and no longer editable, and a delivery that fails must not
    put the interaction back on the fault path this branch exists to keep it off."""
    update = legacy_callback_update(LEGACY_MENU_BUTTON)
    context = build_context(update, app, metrics=metrics_client)
    context.api.mock_method("edit_message").side_effect = BadRequest("Message can't be edited")

    with capture_logs(processors=[merge_contextvars]) as logs:
        await WRAPPED_FALLBACK(update, context)
    await context.flush_metrics()

    failures = [entry for entry in logs if entry["event"] == "Failed to deliver the old-version notice to the user"]
    assert len(failures) == 1
    assert failures[0]["log_level"] == "warning"
    assert failures[0]["reason"] == "old_version_notice_undeliverable"
    assert [entry for entry in logs if entry["event"] == "Answered a legacy bot callback"] == []
    metrics.assert_emitted(name=MetricKey.FAULT, value=0, times=1)


async def test_the_notice_follows_the_language_stored_on_the_caller_account(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient
):
    """These callers were migrated with their accounts, so the language they picked is still on the
    row and beats the tag their client happens to send."""
    mock_session.add_object(create_member(id=1, tg_user_id=DEFAULT_USER_ID, language="es_ES"), query_field="tg_user_id")
    update = legacy_callback_update(LEGACY_MENU_BUTTON, language_code="de")
    context = build_context(update, app, metrics=metrics_client)

    await WRAPPED_FALLBACK(update, context)

    assert old_version_notice("es_ES") != old_version_notice("de_DE"), (
        "the assertion below only means anything while the two languages render differently"
    )
    context.api.assert_edit_message_called(update, old_version_notice("es_ES"))


async def test_the_notice_falls_back_to_the_client_language_without_an_account(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient
):
    """A caller whose row is gone still has the tag their client sends, normalized onto a supported
    locale exactly as it is at registration."""
    update = legacy_callback_update(LEGACY_MENU_BUTTON, language_code="es-MX")
    context = build_context(update, app, metrics=metrics_client)

    await WRAPPED_FALLBACK(update, context)

    context.api.assert_edit_message_called(update, old_version_notice("es_ES"))


async def test_the_notice_falls_back_to_the_client_language_while_the_database_is_down(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient
):
    mock_session.exec = mock.AsyncMock(side_effect=DATABASE_DOWN)
    update = legacy_callback_update(LEGACY_MENU_BUTTON, language_code="es")
    context = build_context(update, app, metrics=metrics_client)

    await WRAPPED_FALLBACK(update, context)

    context.api.assert_edit_message_called(update, old_version_notice("es_ES"))


# ---------------------------------------------------------------------------
# Buttons whose conversation has ended
# ---------------------------------------------------------------------------

# The wire form of a real conversation-scoped registration: the no-limit button of the
# max-participants prompt, reachable only through the edit-meeting conversation.
STALE_CONVERSATION_BUTTON = str(cb.EDIT_MEETING_NO_LIMIT_PARTICIPANTS.with_id(3))


def stale_buttons_screen(lang: str) -> MitupView:
    """The screen a stale conversation tap is expected to leave behind: the main menu, with the
    notice saying why the prompt was taken over."""
    return factory.main_menu_view(RenderContext(lang=lang), message=CommonMessages.STALE_BUTTONS_NOTICE.rich(lang=lang))


def test_conversation_scoped_wire_forms_are_recognised():
    """The set derives from the registrations, so it must accept a bindable=False wire form and
    reject both an unregistered one and one a global handler owns."""
    assert HandlersRegistry.matches_conversation_scoped_callback(STALE_CONVERSATION_BUTTON)
    assert not HandlersRegistry.matches_conversation_scoped_callback(str(UNBOUND_CALLBACK.with_id(3)))
    assert not HandlersRegistry.matches_conversation_scoped_callback("show;main_menu:")


async def test_a_stale_conversation_button_is_replaced_by_the_main_menu(
    app: StubMitupApp,
    mock_session: MockDbSession,
    metrics_client: MetricsClient,
    metrics: MetricAssertions,
):
    """The prompt the button sits on can no longer be acted through, so it becomes the main menu
    with the notice saying why, and the invocation closes as a completed one.

    `mock_session` backs the language lookup made while building that screen.
    """
    update = legacy_callback_update(STALE_CONVERSATION_BUTTON)
    context = build_context(update, app, metrics=metrics_client)

    await WRAPPED_FALLBACK(update, context)
    await context.flush_metrics()

    context.api.assert_edit_message_called(update, stale_buttons_screen(TranslationEngine.FALLBACK_LANG))
    # Answered with no text: the swapped screen carries the whole message, and the empty answer is
    # only what clears the pressed button's spinner.
    context.api.assert_answer_callback_query_called(update, text="", show_alert=False)
    metrics.assert_emitted(name=MetricKey.FAULT, value=0, times=1)


async def test_a_stale_conversation_button_leaves_someone_without_setup_on_the_way_into_it(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient
):
    """The main menu is for people who have set the bot up, so anyone else gets the Start setup offer."""
    mock_session.add_object(
        create_member(id=1, tg_user_id=DEFAULT_USER_ID, status=UserStatus.JOINED_ONLY), query_field="tg_user_id"
    )
    update = legacy_callback_update(STALE_CONVERSATION_BUTTON)
    context = build_context(update, app, metrics=metrics_client)

    await WRAPPED_FALLBACK(update, context)

    lang = TranslationEngine.FALLBACK_LANG
    notice = CommonMessages.STALE_BUTTONS_BEFORE_SETUP.rich(lang=lang)
    context.api.assert_edit_message_called(update, factory.setup_offer_view(lang, notice))
    assert "main menu" not in context.api.call_args("edit_message").kwargs["view"].message.text.lower()


async def test_the_answered_stale_tap_is_recorded_once_without_repeating_the_payload(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient
):
    """One constant-event line is what the stale-buttons saved query counts. The payload rides the
    exit line the wrapper writes for every invocation, so carrying it here too would report it
    twice."""
    update = legacy_callback_update(STALE_CONVERSATION_BUTTON)
    context = build_context(update, app, metrics=metrics_client)

    with capture_logs(processors=[merge_contextvars]) as logs:
        await WRAPPED_FALLBACK(update, context)

    answered = [entry for entry in logs if entry["event"] == "Answered a stale conversation button"]
    assert len(answered) == 1
    assert answered[0]["log_level"] == "info"
    assert answered[0]["update_id"] == update.update_id
    assert "callback_data" not in answered[0]
    assert [entry for entry in logs if entry["event"] == "An error occurred while handling the update"] == []


async def test_a_stale_notice_that_cannot_be_delivered_never_becomes_a_fault(
    app: StubMitupApp,
    mock_session: MockDbSession,
    metrics_client: MetricsClient,
    metrics: MetricAssertions,
):
    """The tapped prompt may be gone or no longer editable, and a delivery that fails must not put
    the interaction back on the fault path this branch exists to keep it off."""
    update = legacy_callback_update(STALE_CONVERSATION_BUTTON)
    context = build_context(update, app, metrics=metrics_client)
    context.api.mock_method("edit_message").side_effect = BadRequest("Message can't be edited")

    with capture_logs(processors=[merge_contextvars]) as logs:
        await WRAPPED_FALLBACK(update, context)
    await context.flush_metrics()

    failures = [entry for entry in logs if entry["event"] == "Failed to deliver the stale-buttons notice to the user"]
    assert len(failures) == 1
    assert failures[0]["log_level"] == "warning"
    assert failures[0]["reason"] == "stale_buttons_notice_undeliverable"
    assert [entry for entry in logs if entry["event"] == "Answered a stale conversation button"] == []
    metrics.assert_emitted(name=MetricKey.FAULT, value=0, times=1)


async def test_a_stale_button_tapped_while_the_database_is_down_gets_the_error_alert(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient
):
    """The account picks the screen that replaces the prompt, so without it the prompt stays."""
    mock_session.exec = mock.AsyncMock(side_effect=DATABASE_DOWN)
    update = legacy_callback_update(STALE_CONVERSATION_BUTTON, language_code="es")
    context = build_context(update, app, metrics=metrics_client)

    with pytest.raises(ApplicationHandlerStop) as raised:
        await WRAPPED_FALLBACK(update, context)

    assert raised.value.state is None
    context.api.assert_answer_callback_query_called(
        update, text=CommonMessages.UNEXPECTED_ERROR_ALERT.text(lang="es_ES"), show_alert=True
    )
    context.api.assert_method_just_called("edit_message", times=0)


async def test_the_stale_notice_replaces_the_prompt_when_the_tap_answer_is_refused(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient
):
    """The main menu is what takes the dead buttons off the screen, so a refused answer must not
    take it along."""
    update = legacy_callback_update(STALE_CONVERSATION_BUTTON)
    context = build_context(update, app, metrics=metrics_client)
    context.api.mock_method("answer_callback_query").side_effect = BadRequest("Query is too old")

    await WRAPPED_FALLBACK(update, context)

    context.api.assert_edit_message_called(update, stale_buttons_screen(TranslationEngine.FALLBACK_LANG))


async def test_the_stale_notice_follows_the_language_stored_on_the_caller_account(
    app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient
):
    """A conversation only ever ran with a registered caller, so the row's language is the one the
    prompt was speaking and the takeover keeps speaking it."""
    mock_session.add_object(create_member(id=1, tg_user_id=DEFAULT_USER_ID, language="es_ES"), query_field="tg_user_id")
    update = legacy_callback_update(STALE_CONVERSATION_BUTTON, language_code="de")
    context = build_context(update, app, metrics=metrics_client)

    await WRAPPED_FALLBACK(update, context)

    assert stale_buttons_screen("es_ES") != stale_buttons_screen("de_DE"), (
        "the assertion below only means anything while the two languages render differently"
    )
    context.api.assert_edit_message_called(update, stale_buttons_screen("es_ES"))


# ---------------------------------------------------------------------------
# Private chat by default
# ---------------------------------------------------------------------------

PROBE_CALLBACK = CallbackData(action="probe", entity="button")

GROUP_CHAT = Chat(id=DEFAULT_CHAT_ID, type=Chat.GROUP)
PRIVATE_CHAT = Chat(id=DEFAULT_CHAT_ID, type=Chat.PRIVATE)

# The registrations that answer outside the caller's own chat with the bot, spelled out so a new
# `private_chat_only=False` cannot join them silently. Every other surface of the bot is private.
REGISTRATIONS_OUTSIDE_THE_PRIVATE_CHAT = {
    MeetingHandlerId.JOIN,
    MeetingHandlerId.LEAVE,
    MeetingHandlerId.INVITE_USERS_CALLBACK,
    MeetingHandlerId.ATTACH_TO_CHAT,
    InlineQueryId.LOAD_CHAT_MEETINGS,
}


def handler_matches(handler: BaseHandler[Update, MitupContext, object], update: Update) -> bool:
    """PTB's own match test: a handler answering with an empty argument list still matched."""
    check = handler.check_update(update)
    return check is not None and check is not False


CHAT_MATCHES: list[tuple[Chat, bool, bool]] = [
    (PRIVATE_CHAT, True, True),
    (GROUP_CHAT, True, False),
    (GROUP_CHAT, False, True),
]


@pytest.mark.parametrize("chat, private_chat_only, matches", CHAT_MATCHES, ids=["private", "group", "group_opted_out"])
def test_a_command_is_matched_only_in_the_private_chat(
    chat: Chat, private_chat_only: bool, matches: bool, app: StubMitupApp
):
    """A command typed in a group reaches the bot whenever it is an administrator there, so the
    filter is what keeps it from answering: no match means no reply at all."""

    @ClearableRegistry.register_command(
        HandlerTestId.SOME_COMMAND, command="probe", private_chat_only=private_chat_only
    )
    async def command_probe(update: Update, context: StubMitupContext): ...

    update = create_update(UpdateRequest(command="probe"), tg_chat=chat)
    # PTB resolves a bare command against the bot's own username before matching it.
    assert update.message is not None
    update.message.set_bot(app.bot)

    assert handler_matches(ClearableRegistry.handlers[HandlerTestId.SOME_COMMAND].handler, update) is matches
    ClearableRegistry.clear()


def test_no_conversation_state_takes_a_command_as_its_input():
    """A state handler that matched a command would save it as the value the step asks for, and the
    conversation's fallback would never answer it."""
    command = create_update(UpdateRequest(command="start"))

    takes_a_command = [
        handler.callback
        for wrapper in HandlersRegistry.handlers.values()
        if wrapper.is_conversation()
        for state_handlers in cast(ConversationHandler, wrapper.handler).states.values()
        for handler in state_handlers
        if isinstance(handler, MessageHandler) and handler.check_update(command)
    ]

    assert takes_a_command == []


def test_every_conversation_has_a_key_end_conversations_can_build():
    """`end_conversations` builds the key from the user alone, which holds while a per-chat
    conversation can only open in the person's private chat."""
    conversations = {
        handler_id: cast(ConversationHandler, wrapper.handler)
        for handler_id, wrapper in HandlersRegistry.handlers.items()
        if wrapper.is_conversation()
    }

    assert all(conversation.per_user and not conversation.per_message for conversation in conversations.values())
    assert {handler_id for handler_id, conversation in conversations.items() if not conversation.per_chat} == {
        MeetingHandlerId.INVITE_USERS_CONVERSATION
    }
    assert all(
        wrapper.private_chat_only
        for conversation in conversations.values()
        if conversation.per_chat
        for wrapper in HandlersRegistry.handlers.values()
        if wrapper.handler in conversation.entry_points
    )


@pytest.mark.parametrize("chat, private_chat_only, matches", CHAT_MATCHES, ids=["private", "group", "group_opted_out"])
def test_a_message_is_matched_only_in_the_private_chat(chat: Chat, private_chat_only: bool, matches: bool):
    """An administrator bot is handed every message of the group, and the text handlers of the
    conversations would otherwise read them as answers to a prompt."""

    @ClearableRegistry.register_message(HandlerTestId.BINDABLE, filters=TEXT, private_chat_only=private_chat_only)
    async def typed_message_handler(update: Update, context: StubMitupContext): ...

    update = create_update(UpdateRequest(message_text="typed in the group"), tg_chat=chat)

    assert handler_matches(ClearableRegistry.handlers[HandlerTestId.BINDABLE].handler, update) is matches
    ClearableRegistry.clear()


async def test_a_callback_query_from_the_private_chat_reaches_the_callback(app: StubMitupApp):
    """The gate is the default on every button, so the ordinary tap has to go through it untouched."""
    called = mock.AsyncMock(return_value="RESULT")

    @ClearableRegistry.register_callback_query(HandlerTestId.BINDABLE, callback_data=PROBE_CALLBACK)
    async def callback_query_probe(update: Update, context: StubMitupContext):
        return await called(update, context)

    private_tap = create_update(UpdateRequest(callback_query=PROBE_CALLBACK), tg_chat=PRIVATE_CHAT)
    result = await invoke(HandlerTestId.BINDABLE, private_tap, build_context(private_tap, app))

    called.assert_awaited_once()
    assert result == "RESULT"
    ClearableRegistry.clear()


OUTSIDE_TAPS: list[tuple[UpdateRequest, Chat | None, str]] = [
    (UpdateRequest(callback_query=PROBE_CALLBACK), GROUP_CHAT, "shared_chat"),
    (UpdateRequest(callback_query=PROBE_CALLBACK, from_bot_chat=False), None, "inline_message"),
]


@pytest.mark.parametrize("request_data, chat, reason", OUTSIDE_TAPS, ids=["group_chat", "inline_message"])
async def test_a_callback_query_from_outside_the_private_chat_is_answered_with_the_alert(
    request_data: UpdateRequest,
    chat: Chat | None,
    reason: str,
    app: StubMitupApp,
    mock_session: MockDbSession,
    metrics_client: MetricsClient,
    metrics: MetricAssertions,
):
    """Callback data is client-forgeable and a shared card can be tapped from any chat, so a private
    screen has to refuse the tap itself. It is a refusal the bot means to make, not a defect: the
    caller gets the alert, the message they tapped is left standing, and the invocation closes as a
    completed one.

    `mock_session` backs the language lookup made while building that alert.
    """
    called = mock.AsyncMock(return_value="RESULT")

    @ClearableRegistry.register_callback_query(HandlerTestId.BINDABLE, callback_data=PROBE_CALLBACK)
    async def callback_query_probe(update: Update, context: StubMitupContext):
        return await called(update, context)

    outside_tap = create_update(request_data, tg_chat=chat)
    context = build_context(outside_tap, app, metrics=metrics_client)

    with capture_logs(processors=[merge_contextvars]) as logs:
        result = await invoke(HandlerTestId.BINDABLE, outside_tap, context)

    called.assert_not_awaited()
    assert result is None
    context.api.assert_answer_callback_query_called(
        outside_tap,
        text=CommonMessages.PRIVATE_CHAT_ONLY_ALERT.text(lang=TranslationEngine.FALLBACK_LANG),
        show_alert=True,
    )
    context.api.assert_method_just_called("edit_message", times=0)

    refusals = [entry for entry in logs if entry["event"] == "Rejected interaction from outside the private chat"]
    assert len(refusals) == 1
    assert refusals[0]["log_level"] == "info"
    assert refusals[0]["reason"] == reason
    assert refusals[0]["update_id"] == outside_tap.update_id
    assert [entry for entry in logs if entry["event"] == "An error occurred while handling the update"] == []
    metrics.assert_emitted(name=MetricKey.FAULT, value=0, times=1)
    ClearableRegistry.clear()


async def test_the_private_chat_alert_falls_back_to_the_client_language_while_the_database_is_down(
    app: StubMitupApp, mock_session: MockDbSession
):
    mock_session.exec = mock.AsyncMock(side_effect=DATABASE_DOWN)
    update = create_update(UpdateRequest(callback_query=PROBE_CALLBACK, language_code="es"), tg_chat=GROUP_CHAT)
    context = build_context(update, app)

    await answer_outside_private_chat(context, update)

    context.api.assert_answer_callback_query_called(
        update, text=CommonMessages.PRIVATE_CHAT_ONLY_ALERT.text(lang="es_ES"), show_alert=True
    )


async def test_an_opted_out_callback_query_runs_from_a_group(app: StubMitupApp):
    """The buttons of a shared card are tapped where the card sits, so the opt-out has to let the
    callback through with no alert of its own."""
    called = mock.AsyncMock(return_value="RESULT")

    @ClearableRegistry.register_callback_query(
        HandlerTestId.BINDABLE, callback_data=PROBE_CALLBACK, private_chat_only=False
    )
    async def callback_query_probe(update: Update, context: StubMitupContext):
        return await called(update, context)

    group_tap = create_update(UpdateRequest(callback_query=PROBE_CALLBACK), tg_chat=GROUP_CHAT)
    context = build_context(group_tap, app)
    result = await invoke(HandlerTestId.BINDABLE, group_tap, context)

    called.assert_awaited_once()
    assert result == "RESULT"
    context.api.assert_method_just_called("answer_callback_query", times=0)
    ClearableRegistry.clear()


def test_the_registrations_that_work_outside_the_private_chat_are_the_shared_surfaces():
    """Every opt-out is a screen somebody else's chat can see, so the set is pinned rather than
    trusted: a registration that opts out silently fails here instead of shipping a private screen
    into a group."""
    gated_kinds = (CallbackQueryHandler, CommandHandler, MessageHandler)
    opted_out = {
        handler_id
        for handler_id, wrapper in HandlersRegistry.handlers.items()
        if isinstance(wrapper.handler, gated_kinds) and not wrapper.private_chat_only
    }

    assert opted_out == REGISTRATIONS_OUTSIDE_THE_PRIVATE_CHAT


def test_cannot_register_same_inline_handler_twice():
    """Registering the same handler_id via register_inline_handler twice raises HandlerRegisteredError."""

    @ClearableRegistry.register_inline_handler(HandlerTestId.BINDABLE)
    async def my_inline_handler(update: Update, context: StubMitupContext):
        pass

    with pytest.raises(HandlerRegisteredError):

        @ClearableRegistry.register_inline_handler(HandlerTestId.BINDABLE)
        async def another_inline_handler(update: Update, context: StubMitupContext):
            pass

    ClearableRegistry.clear()


async def test_all_handlers_emit_handler_metrics(app: StubMitupApp, update: Update, mock_session: MockDbSession):
    await app.initialize()

    # Define check_stat that is valid for conversation handlers
    check_state = [ConversationHandler.END, None, mock.AsyncMock(return_value=ConversationHandler.END), True]

    # Use a shared metrics client so we can aggregate all records across handler calls
    shared_client = make_test_metrics_client()
    valid_handlers = 0

    for wrapper in HandlersRegistry.handlers.values():
        # Ignore conversation handlers because those are never executed, only handlers registered in them
        if wrapper.is_conversation():
            continue

        valid_handlers += 1

        handler_context = build_context(update, app, metrics=shared_client)
        # Handlers that claim their update raise ApplicationHandlerStop after emitting
        # the same TIME/FAULT metrics, so absorbing it keeps the counts intact.
        with suppress(ApplicationHandlerStop):
            await wrapper.handler.handle_update(update, app, check_state, handler_context)

    # Every handler emits exactly one dimensionless TIME record and exactly one dimensionless FAULT
    # record (handler identity rides as an EMF property, so there is no separate
    # per-handler-dimensioned copy — issue #205). The FAULT sample lands on every exit path,
    # including the handlers whose in-memory conversation state was missing: those are reclassified
    # to CONTEXT_LOST for alarming but still close the invocation on FAULT=0.
    metrics = MetricAssertions(shared_client)
    metrics.assert_emitted(name=MetricKey.TIME, value=AnyFloat(), unit=MetricUnit.MILLISECONDS, times=valid_handlers)
    metrics.assert_emitted(name=MetricKey.FAULT, times=valid_handlers)


# ---------------------------------------------------------------------------
# Error path of the metrics wrapper
# ---------------------------------------------------------------------------


async def test_handled_error_ends_the_conversation(
    update: Update, app: StubMitupApp, mock_session: MockDbSession, metrics_client: MetricsClient
):
    """A callback whose exception the wrapper handles carries END to PTB, so no conversation stays live
    behind the screen the error handler leaves the user on.

    `mock_session` backs the language lookup the error handler makes while building that screen.
    """

    @ClearableRegistry.register_command(HandlerTestId.SOME_COMMAND, command="boom")
    async def command_boom(update: Update, context: StubMitupContext):
        raise RuntimeError("something went wrong mid-flow")

    with pytest.raises(ApplicationHandlerStop) as raised:
        await invoke(HandlerTestId.SOME_COMMAND, update, build_context(update, app, metrics=metrics_client))

    assert raised.value.state == ConversationHandler.END
    ClearableRegistry.clear()


async def test_claimed_update_keeps_carrying_its_state(
    update: Update, app: StubMitupApp, metrics_client: MetricsClient, metrics: MetricAssertions
):
    """ApplicationHandlerStop is a success path: the wrapper re-raises it untouched so the state it
    carries still reaches PTB, and the invocation still closes on its one FAULT=0 sample."""

    @ClearableRegistry.register_command(HandlerTestId.SOME_COMMAND, command="claiming")
    async def command_claiming(update: Update, context: StubMitupContext):
        raise ApplicationHandlerStop(ConversationStates.STATE_ONE)

    with pytest.raises(ApplicationHandlerStop) as raised:
        await invoke(HandlerTestId.SOME_COMMAND, update, build_context(update, app, metrics=metrics_client))

    assert raised.value.state == ConversationStates.STATE_ONE
    metrics.assert_emitted(name=MetricKey.FAULT, value=0, times=1)
    ClearableRegistry.clear()


# The three shapes the wrapper has to tell apart. Which value each individual exception maps to is
# the error handler's business and is asserted per branch in test_error_handler.py; here the
# emission is one shared line, so a fourth exception would exercise identical code. `ty` rejects a
# branch that exits without an outcome, so a silently-added exit cannot regress past the checker.
FAULT_CLASSIFICATIONS = [
    pytest.param(RuntimeError("boom"), 1, False, id="genuine_fault"),
    pytest.param(
        ContextPropertyNotSetError("User data 'meeting_id' requested but not set"), 0, False, id="handled_error"
    ),
    pytest.param(RuntimeError("boom"), 1, True, id="error_handler_itself_raises"),
]


@pytest.mark.parametrize("error, expected_fault, error_handler_raises", FAULT_CLASSIFICATIONS)
async def test_every_classified_exit_lands_exactly_one_fault_sample(
    update: Update,
    app: StubMitupApp,
    mock_session: MockDbSession,
    metrics_client: MetricsClient,
    metrics: MetricAssertions,
    error: Exception,
    expected_fault: float,
    error_handler_raises: bool,
):
    """The fault-rate alarm reads FAULT's SampleCount as its request denominator, so an invocation
    the error handler answers without a fault must still land a 0 sample rather than nothing. A
    rolling deploy produces a burst of exactly this context loss by design, at the moment the ECS
    rollback bake is reading that alarm. An error handler that breaks mid-answer is the one case
    where the wrapper has to classify the fault itself."""

    @ClearableRegistry.register_command(HandlerTestId.SOME_COMMAND, command="classify")
    async def command_classify(update: Update, context: StubMitupContext):
        raise error

    context = build_context(update, app, metrics=metrics_client)
    with capture_logs(processors=[merge_contextvars]) as logs:
        if error_handler_raises:
            broken = mock.patch(
                "mitup_bot.handlers.registry.error_handler",
                new_callable=mock.AsyncMock,
                side_effect=ValueError("the error handler blew up"),
            )
            # The error handler's own exception still leaves for process_update, unhandled.
            with broken, pytest.raises(ValueError, match="the error handler blew up"):
                await invoke(HandlerTestId.SOME_COMMAND, update, context)
        else:
            with suppress(ApplicationHandlerStop):
                await invoke(HandlerTestId.SOME_COMMAND, update, context)

    metrics.assert_emitted(name=MetricKey.FAULT, value=expected_fault, times=1)
    if expected_fault:
        # Both fault shapes name the exception the *callback* raised. An error handler that broke
        # while answering it does not rename the fault after itself.
        metrics.assert_emitted(name=MetricKey.FAULT, value=1, properties={"error_type": "builtins.RuntimeError"})

    if error_handler_raises:
        # The escaping exception reaches PTB only after the contextvars have unwound, so this line
        # is the sole record of the failure that can be joined to the invocation it broke.
        failures = [entry for entry in logs if entry["event"] == "Error handler failed while answering a fault"]
        assert len(failures) == 1
        entry = failures[0]
        assert entry["log_level"] == "error"
        assert entry["exc_info"] is True
        assert entry["original_error_type"] == "builtins.RuntimeError"
        assert entry["handler"] == HandlerTestId.SOME_COMMAND.dimension
        assert entry["update_id"] == update.update_id
    ClearableRegistry.clear()


# ---------------------------------------------------------------------------
# Conversation handler registration (merged from test_conversation.py)
# ---------------------------------------------------------------------------


class CommandsTestId(HandlerId):
    COMMAND_REGISTERED = "new_command_registered"
    COMMAND_REGISTERED_2 = "other new command registered"
    COMMAND_NOT_REGISTERED = "not_registered"


class ConversationsTestId(HandlerId):
    CONVERSATION_WITH_NO_HANDLERS = "conversation_with_no_handlers"
    CONVERSATION_WITH_HANDLERS = "conversation_with_handlers"


def test_conversation_fails_without_existing_handler():
    @HandlersRegistry.register_command(CommandsTestId.COMMAND_REGISTERED)
    async def command_custom_new(update: Update, context: StubMitupContext):
        return "Done!"

    with pytest.raises(HandlerNotRegistered):
        HandlersRegistry.register_conversation_handler(
            ConversationsTestId.CONVERSATION_WITH_NO_HANDLERS,
            entry_points_handler_names=[CommandsTestId.COMMAND_REGISTERED],
            states={
                ConversationSettingsState.TIMEZONE: [CommandsTestId.COMMAND_NOT_REGISTERED],
            },
            fallbacks=[CommandsTestId.COMMAND_REGISTERED],
        )


def test_conversation_handler_can_be_registered():
    @HandlersRegistry.register_command(CommandsTestId.COMMAND_REGISTERED_2)
    async def command_conversation_registered(update: Update, context: StubMitupContext):
        return "Done!"

    HandlersRegistry.register_conversation_handler(
        ConversationsTestId.CONVERSATION_WITH_HANDLERS,
        entry_points_handler_names=[CommandsTestId.COMMAND_REGISTERED_2],
        states={
            ConversationSettingsState.TIMEZONE: [CommandsTestId.COMMAND_REGISTERED_2],
        },
        fallbacks=[CommandsTestId.COMMAND_REGISTERED_2],
    )

    assert ConversationsTestId.CONVERSATION_WITH_HANDLERS in HandlersRegistry.handlers


# ---------------------------------------------------------------------------
# Admin-only gate (admin_only=True on register_command/message/callback_query)
# ---------------------------------------------------------------------------


def admin_context(update: Update, app: StubMitupApp) -> StubMitupContext:
    """A context whose acting user (DEFAULT_USER_ID) is on the admin allowlist."""
    app.bot_data[BOT_CONFIG_KEY] = create_bot_config([DEFAULT_USER_ID])
    return build_context(update, app)


def non_admin_context(update: Update, app: StubMitupApp) -> StubMitupContext:
    """A context whose acting user is not on the (empty) admin allowlist."""
    app.bot_data[BOT_CONFIG_KEY] = create_bot_config([])
    return build_context(update, app)


async def invoke(handler_id: HandlerId, update: Update, context: StubMitupContext) -> object:
    """Run a ClearableRegistry handler's wrapped callback (metrics, gate and empty answer)."""
    result = await ClearableRegistry.handlers[handler_id].handler.callback(update, context)
    await context.flush_metrics()
    return result


async def test_admin_only_command_runs_for_admin(update: Update, app: StubMitupApp):
    called = mock.AsyncMock(return_value="RESULT")

    @ClearableRegistry.register_command(HandlerTestId.SOME_COMMAND, command="admincmd", admin_only=True)
    async def command_admin(update: Update, context: StubMitupContext):
        return await called(update, context)

    result = await invoke(HandlerTestId.SOME_COMMAND, update, admin_context(update, app))

    called.assert_awaited_once()
    assert result == "RESULT"
    ClearableRegistry.clear()


async def test_admin_only_command_dropped_for_non_admin(
    update: Update, app: StubMitupApp, caplog: pytest.LogCaptureFixture
):
    called = mock.AsyncMock(return_value="RESULT")
    caplog.set_level(logging.WARNING)

    @ClearableRegistry.register_command(HandlerTestId.SOME_COMMAND, command="admincmd", admin_only=True)
    async def command_admin(update: Update, context: StubMitupContext):
        return await called(update, context)

    result = await invoke(HandlerTestId.SOME_COMMAND, update, non_admin_context(update, app))

    called.assert_not_awaited()
    assert result is None
    # The event string, level and fields are alarm contract, pinned literally: a CloudWatch metric
    # filter in the infra repo matches the event byte-for-byte to fire MitupAdminGateProbed on a
    # single occurrence, and the fields are its triage path. The gate is shared by every register_*
    # variant, so the line is pinned here once, not per handler type.
    dropped = log_record(caplog, "Dropped update for admin-only handler from non-admin user")
    assert dropped.levelname == "WARNING"
    assert dropped.__dict__["handler"] == str(HandlerTestId.SOME_COMMAND)
    assert dropped.__dict__["tg_user_id"] == DEFAULT_USER_ID
    ClearableRegistry.clear()


async def test_admin_only_message_runs_for_admin(update: Update, app: StubMitupApp):
    called = mock.AsyncMock(return_value="RESULT")

    @ClearableRegistry.register_message(HandlerTestId.BINDABLE, filters=TEXT, admin_only=True)
    async def message_admin(update: Update, context: StubMitupContext):
        return await called(update, context)

    await invoke(HandlerTestId.BINDABLE, update, admin_context(update, app))

    called.assert_awaited_once()
    ClearableRegistry.clear()


async def test_admin_only_message_dropped_for_non_admin(update: Update, app: StubMitupApp):
    called = mock.AsyncMock(return_value="RESULT")

    @ClearableRegistry.register_message(HandlerTestId.BINDABLE, filters=TEXT, admin_only=True)
    async def message_admin(update: Update, context: StubMitupContext):
        return await called(update, context)

    result = await invoke(HandlerTestId.BINDABLE, update, non_admin_context(update, app))

    called.assert_not_awaited()
    assert result is None
    ClearableRegistry.clear()


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=True)], indirect=True)
async def test_admin_only_callback_query_runs_for_admin(update: Update, app: StubMitupApp):
    called = mock.AsyncMock(return_value="RESULT")

    @ClearableRegistry.register_callback_query(HandlerTestId.BINDABLE, admin_only=True)
    async def callback_query_admin(update: Update, context: StubMitupContext):
        return await called(update, context)

    context = admin_context(update, app)
    await invoke(HandlerTestId.BINDABLE, update, context)

    called.assert_awaited_once()
    ClearableRegistry.clear()


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=True)], indirect=True)
async def test_admin_only_callback_query_dropped_for_non_admin_still_answers(update: Update, app: StubMitupApp):
    """A forged/stale callback from a non-admin is dropped, but still gets the empty answer, so the
    Telegram client spinner clears."""
    called = mock.AsyncMock(return_value="RESULT")

    @ClearableRegistry.register_callback_query(HandlerTestId.BINDABLE, admin_only=True)
    async def callback_query_admin(update: Update, context: StubMitupContext):
        return await called(update, context)

    context = non_admin_context(update, app)
    # The real api, so the assertion covers the request Telegram gets.
    context.api = cast(MockApi, build_api(context))
    result = await invoke(HandlerTestId.BINDABLE, update, context)

    called.assert_not_awaited()
    assert result is None
    assert update.callback_query is not None
    context.bot.answer_callback_query.assert_awaited_once_with(
        update.callback_query.id, text=None, show_alert=False, url=None
    )
    ClearableRegistry.clear()


@pytest.mark.parametrize("session_decorator", [db.with_session, db.with_session(write=True)], ids=["direct", "queued"])
@pytest.mark.parametrize("update", [UpdateRequest(callback_query=True)], indirect=True)
async def test_a_tap_the_handler_answered_gets_no_second_request(
    update: Update, app: StubMitupApp, mock_session: MockDbSession, session_decorator: Callable[..., Any]
):
    context = build_context(update, app)
    # The real api, not MockApi: only the real one remembers the tap it answered.
    context.api = cast(MockApi, build_api(context))

    @ClearableRegistry.register_callback_query(HandlerTestId.BINDABLE)
    @session_decorator
    async def callback_query_join(session: AsyncSession, update: Update, context: StubMitupContext):
        await context.api.answer_callback_query(update, "You joined")

    await invoke(HandlerTestId.BINDABLE, update, context)

    assert update.callback_query is not None
    context.bot.answer_callback_query.assert_awaited_once_with(
        update.callback_query.id, text="You joined", show_alert=False, url=None
    )
    ClearableRegistry.clear()


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=True)], indirect=True)
async def test_a_tap_whose_handler_claims_the_update_gets_the_empty_answer(update: Update, app: StubMitupApp):
    context = build_context(update, app)
    context.api = cast(MockApi, build_api(context))

    @ClearableRegistry.register_callback_query(HandlerTestId.BINDABLE)
    async def callback_query_claim(update: Update, context: StubMitupContext):
        raise ApplicationHandlerStop("NEXT_STATE")

    with pytest.raises(ApplicationHandlerStop) as stop:
        await invoke(HandlerTestId.BINDABLE, update, context)

    assert stop.value.state == "NEXT_STATE"
    assert update.callback_query is not None
    context.bot.answer_callback_query.assert_awaited_once_with(
        update.callback_query.id, text=None, show_alert=False, url=None
    )
    ClearableRegistry.clear()


async def test_a_tap_whose_handler_fails_is_left_for_the_error_handler(app: StubMitupApp, mock_session: MockDbSession):
    """The alert only reaches the user as the first answer to the tap."""
    update = create_update(UpdateRequest(callback_query=True), tg_chat=Chat(id=DEFAULT_CHAT_ID, type=Chat.GROUP))
    context = build_context(update, app)
    context.api = cast(MockApi, build_api(context))

    @ClearableRegistry.register_callback_query(HandlerTestId.BINDABLE, private_chat_only=False)
    async def callback_query_broken(update: Update, context: StubMitupContext):
        raise RuntimeError("boom")

    with pytest.raises(ApplicationHandlerStop):
        await invoke(HandlerTestId.BINDABLE, update, context)

    assert update.callback_query is not None
    context.bot.answer_callback_query.assert_awaited_once_with(
        update.callback_query.id,
        text=CommonMessages.UNEXPECTED_ERROR_ALERT.text(lang=TranslationEngine.FALLBACK_LANG),
        show_alert=True,
        url=None,
    )
    ClearableRegistry.clear()


@pytest.mark.parametrize("update", [UpdateRequest(user=False)], indirect=True)
async def test_admin_only_dropped_when_no_effective_user(update: Update, app: StubMitupApp):
    """No effective user means no admin identity, so the gate drops the update even when the
    allowlist is non-empty."""
    called = mock.AsyncMock(return_value="RESULT")

    @ClearableRegistry.register_message(HandlerTestId.BINDABLE, filters=TEXT, admin_only=True)
    async def message_admin(update: Update, context: StubMitupContext):
        return await called(update, context)

    # Allowlist is non-empty, but the update carries no effective user.
    app.bot_data[BOT_CONFIG_KEY] = create_bot_config([DEFAULT_USER_ID])
    result = await invoke(HandlerTestId.BINDABLE, update, build_context(update, app))

    called.assert_not_awaited()
    assert result is None
    ClearableRegistry.clear()


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=True)], indirect=True)
async def test_post_commit_drain_failure_never_reaches_the_error_handler(
    update: Update,
    app: StubMitupApp,
    metrics_client: MetricsClient,
    metrics: MetricAssertions,
    mock_session: MockDbSession,
    monkeypatch: pytest.MonkeyPatch,
):
    """The user's action committed before the queued calls ran, so a delivery that fails
    afterwards leaves them on the screen the handler rendered — the error handler, which would
    replace it with the generic error screen, is never reached."""
    monkeypatch.setattr("mitup_bot.api_wrapper.sleep", mock.AsyncMock())
    context = build_context(update, app, metrics=metrics_client)
    # The real api, not MockApi: the post-commit drain is what this exercises.
    context.api = cast(MockApi, build_api(context))
    edits = 0

    def edit_message(*args: Any, **kwargs: Any) -> object:
        nonlocal edits
        edits += 1
        # Only the user's own screen is reachable; the shared cards time out.
        if edits == 1:
            return mock.MagicMock()
        raise TimedOut()

    context.bot.do_api_request.side_effect = edit_message

    @db.with_session(write=True)
    async def leave_meeting(session: AsyncSession, update: Update, context: StubMitupContext):
        await context.api.edit_message(update, "You left the meeting")
        await context.api.edit_message(update, "card shared in another chat")

    wrapped = callback_with_metrics(HandlerTestId.BINDABLE, "CallbackQuery", leave_meeting, Env.PROD)

    with mock.patch("mitup_bot.handlers.registry.error_handler") as error_handler:
        await wrapped(update, context)
    await context.flush_metrics()

    error_handler.assert_not_called()
    assert rich_call(context.bot, 0).html == "You left the meeting"
    # The interaction is counted as completed; the drain records its own failure separately.
    metrics.assert_emitted(name=MetricKey.FAULT, value=0)
    metrics.assert_emitted(name=MetricKey.POST_COMMIT_API_FAULT)


@pytest.mark.parametrize("session_decorator", [db.with_session, db.with_session(write=True)], ids=["direct", "queued"])
@pytest.mark.parametrize("update", [UpdateRequest(callback_query=True)], indirect=True)
async def test_a_tap_handled_too_late_to_answer_ends_normally(
    update: Update,
    app: StubMitupApp,
    metrics_client: MetricsClient,
    metrics: MetricAssertions,
    mock_session: MockDbSession,
    session_decorator: Callable[..., Any],
):
    """Nothing broke when Telegram stops waiting for the answer, so no error screen replaces the
    one the user is on and neither fault metric counts it."""
    context = build_context(update, app, metrics=metrics_client)
    # The real api, not MockApi: the refusal is handled inside it.
    context.api = cast(MockApi, build_api(context))
    context.bot.answer_callback_query.side_effect = BadRequest(
        "Query is too old and response timeout expired or query id is invalid"
    )

    @session_decorator
    async def answer_tap(session: AsyncSession, update: Update, context: StubMitupContext) -> str:
        await context.api.answer_callback_query(update, "Invitations are closed", show_alert=True)
        return "RESULT"

    with capture_logs() as logs:
        result = await callback_with_metrics(HandlerTestId.BINDABLE, "CallbackQuery", answer_tap, Env.PROD)(
            update, context
        )

    assert result == "RESULT"
    context.bot.do_api_request.assert_not_called()
    metrics.assert_emitted(name=MetricKey.FAULT, value=0, times=1)
    metrics.assert_not_emitted(name=MetricKey.POST_COMMIT_API_FAULT)
    assert [entry["event"] for entry in logs if entry["log_level"] in ("warning", "error")] == [
        "Callback query answer refused"
    ]


# ---------------------------------------------------------------------------
# The handler entry/exit pair
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=cb.EDIT_MEETING.with_id(7))], indirect=True)
async def test_the_entry_line_names_what_the_user_pressed(
    update: Update, app: StubMitupApp, mock_session: MockDbSession
):
    """What the user tapped exists nowhere in the log today; the entry line is where it lands."""

    @ClearableRegistry.register_callback_query(HandlerTestId.BINDABLE)
    async def callback_query_probe(update: Update, context: StubMitupContext): ...

    assert update.callback_query is not None
    context = build_context(update, app)
    with capture_logs() as logs:
        await invoke(HandlerTestId.BINDABLE, update, context)

    entries = [entry for entry in logs if entry["event"] == "Entering handler"]
    assert len(entries) == 1
    assert entries[0]["log_level"] == "debug"
    assert entries[0]["callback_data"] == update.callback_query.data
    ClearableRegistry.clear()


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=cb.EDIT_MEETING.with_id(7))], indirect=True)
async def test_the_exit_line_names_the_button_that_was_pressed(
    update: Update, app: StubMitupApp, mock_session: MockDbSession
):
    """Prod runs INFO, where the entry line does not exist — so the exit line is the only record of
    which button produced the interaction."""

    @ClearableRegistry.register_callback_query(HandlerTestId.BINDABLE)
    async def callback_query_probe(update: Update, context: StubMitupContext): ...

    assert update.callback_query is not None
    context = build_context(update, app)
    with capture_logs() as logs:
        await invoke(HandlerTestId.BINDABLE, update, context)

    exits = [entry for entry in logs if entry["event"] == "Leaving handler"]
    assert len(exits) == 1
    assert exits[0]["log_level"] == "info"
    assert exits[0]["callback_data"] == update.callback_query.data
    assert "command" not in exits[0]
    ClearableRegistry.clear()


@pytest.mark.parametrize("update", [UpdateRequest(command="whoami", command_args="a-deep-link-payload")], indirect=True)
async def test_the_exit_line_names_the_command_without_its_arguments(
    update: Update, app: StubMitupApp, mock_session: MockDbSession
):
    """The command is a bounded value, but what follows it is free user text — a deep-link payload,
    a search term — that no log line may carry."""

    @ClearableRegistry.register_command(HandlerTestId.SOME_COMMAND, command="whoami")
    async def command_whoami(update: Update, context: StubMitupContext): ...

    context = build_context(update, app)
    with capture_logs() as logs:
        await invoke(HandlerTestId.SOME_COMMAND, update, context)

    exits = [entry for entry in logs if entry["event"] == "Leaving handler"]
    assert len(exits) == 1
    assert exits[0]["command"] == "/whoami"
    assert "a-deep-link-payload" not in str(exits[0])
    assert "callback_data" not in exits[0]
    ClearableRegistry.clear()


@pytest.mark.parametrize("update", [UpdateRequest(message_text="what the user typed")], indirect=True)
async def test_the_exit_line_names_no_input_for_a_plain_message(
    update: Update, app: StubMitupApp, mock_session: MockDbSession
):
    """A message that is not a command is free user text end to end, so nothing about what was typed
    reaches the line."""

    @ClearableRegistry.register_message(HandlerTestId.BINDABLE, filters=TEXT)
    async def typed_message_handler(update: Update, context: StubMitupContext): ...

    context = build_context(update, app)
    with capture_logs() as logs:
        await invoke(HandlerTestId.BINDABLE, update, context)

    exits = [entry for entry in logs if entry["event"] == "Leaving handler"]
    assert len(exits) == 1
    assert "callback_data" not in exits[0]
    assert "command" not in exits[0]
    assert "what the user typed" not in str(exits[0])
    ClearableRegistry.clear()


HANDLER_EXITS: list[tuple[object, str, str]] = [
    (ConversationSettingsState.TIMEZONE, "success", "TIMEZONE"),
    (None, "success", "none"),
    (ConversationHandler.END, "success", "end"),
]


@pytest.mark.parametrize("return_value, outcome, result", HANDLER_EXITS, ids=["state", "no-state", "end"])
async def test_the_exit_line_reports_the_conversation_transition(
    return_value: object,
    outcome: str,
    result: str,
    update: Update,
    app: StubMitupApp,
    mock_session: MockDbSession,
):
    """PTB reads the return value as the next conversation state and the wrapper then drops it —
    this is the only record that the user moved (or did not) between steps."""

    @ClearableRegistry.register_command(HandlerTestId.SOME_COMMAND, command="transition")
    async def command_transition(update: Update, context: StubMitupContext):
        return return_value

    context = build_context(update, app)
    with capture_logs() as logs:
        await invoke(HandlerTestId.SOME_COMMAND, update, context)

    exits = [entry for entry in logs if entry["event"] == "Leaving handler"]
    assert len(exits) == 1
    assert exits[0]["log_level"] == "info"
    assert exits[0]["outcome"] == outcome
    assert exits[0]["result"] == result
    ClearableRegistry.clear()


async def test_a_claimed_update_is_reported_as_a_handler_stop(
    update: Update, app: StubMitupApp, mock_session: MockDbSession
):
    """`ApplicationHandlerStop` stops every remaining handler group and has never been visible."""

    @ClearableRegistry.register_command(HandlerTestId.SOME_COMMAND, command="claiming")
    async def command_claiming(update: Update, context: StubMitupContext):
        raise ApplicationHandlerStop(ConversationSettingsState.TIMEZONE)

    context = build_context(update, app)
    with capture_logs() as logs, suppress(ApplicationHandlerStop):
        await invoke(HandlerTestId.SOME_COMMAND, update, context)

    exits = [entry for entry in logs if entry["event"] == "Leaving handler"]
    assert [(entry["outcome"], entry["result"]) for entry in exits] == [("handler_stop", "TIMEZONE")]
    ClearableRegistry.clear()


async def test_a_handled_error_is_reported_as_an_error_exit(
    update: Update, app: StubMitupApp, mock_session: MockDbSession
):
    """The error handler ends the flow, so the exit line pairs `error` with the END it forced."""

    @ClearableRegistry.register_command(HandlerTestId.SOME_COMMAND, command="failing")
    async def command_failing(update: Update, context: StubMitupContext):
        raise RuntimeError("boom")

    context = build_context(update, app)
    with capture_logs() as logs, suppress(ApplicationHandlerStop):
        await invoke(HandlerTestId.SOME_COMMAND, update, context)

    exits = [entry for entry in logs if entry["event"] == "Leaving handler"]
    assert [(entry["outcome"], entry["result"]) for entry in exits] == [("error", "end")]
    ClearableRegistry.clear()


@pytest.mark.parametrize("faulted", [False, True], ids=["clean", "faulted"])
async def test_the_invocation_reports_itself_to_the_update_trace(
    faulted: bool, update: Update, app: StubMitupApp, mock_session: MockDbSession
):
    """The processor writes the update's exit line from outside this wrapper and PTB tells it
    nothing, so `handled` vs `unrouted` vs `failed` rests on this report."""

    @ClearableRegistry.register_command(HandlerTestId.SOME_COMMAND, command="reporting")
    async def command_reporting(update: Update, context: StubMitupContext):
        if faulted:
            raise RuntimeError("boom")

    trace = UpdateTrace()
    token = UPDATE_TRACE.set(trace)
    try:
        with suppress(ApplicationHandlerStop):
            await invoke(HandlerTestId.SOME_COMMAND, update, build_context(update, app))
    finally:
        UPDATE_TRACE.reset(token)

    assert trace.handlers_run == 1
    assert trace.fault_recorded is faulted
    ClearableRegistry.clear()


# ---------------------------------------------------------------------------
# The PTB error handler
# ---------------------------------------------------------------------------


def test_bind_registers_the_ptb_error_handler():
    """Without it PTB logs whatever escapes a callback itself, uncorrelated and unmeasured."""
    app = ApplicationBuilder().token("AAA").build()

    HandlersRegistry.bind(app)

    assert process_update_error in app.error_handlers


async def test_an_error_outside_any_handler_is_correlated_and_counted(
    update: Update, app: StubMitupApp, metrics_client: MetricsClient, metrics: MetricAssertions
):
    context = build_context(update, app, metrics=metrics_client)
    context.error = RuntimeError("nothing owned this")

    with capture_logs(processors=[merge_contextvars]) as logs:
        await process_update_error(update, context)

    lines = [entry for entry in logs if entry["event"] == "An update failed outside its handler"]
    assert len(lines) == 1
    assert lines[0]["update_id"] == update.update_id
    assert lines[0]["error_type"] == "builtins.RuntimeError"
    metrics.assert_emitted(name=MetricKey.FAULT, value=1, times=1)


async def test_an_error_a_wrapped_invocation_already_recorded_is_left_alone(
    update: Update, app: StubMitupApp, metrics_client: MetricsClient, metrics: MetricAssertions
):
    """The invocation owns a failure that passed through it, on both planes: the registry writes
    the line and `Fault` is exactly-once per invocation. Repeating either here would double-log
    every re-raise and halve the value the fault-rate alarm reads on twice the denominator."""
    context = build_context(update, app, metrics=metrics_client)
    context.error = RuntimeError("the error handler blew up while answering")

    token = UPDATE_TRACE.set(UpdateTrace(handlers_run=1, fault_recorded=True))
    try:
        with capture_logs() as logs:
            await process_update_error(update, context)
    finally:
        UPDATE_TRACE.reset(token)
    await context.flush_metrics()

    assert logs == []
    metrics.assert_not_emitted(name=MetricKey.FAULT)
