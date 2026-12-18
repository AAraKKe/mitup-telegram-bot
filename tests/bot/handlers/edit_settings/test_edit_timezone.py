import logging
from typing import cast
from unittest import mock

import pytest
from telegram import Location, Message, Update
from telegram.ext import ConversationHandler

from mitup_bot.custom_context import ContextId
from mitup_bot.handlers.edit_settings.edit_timezone import (
    callback_query_timezone,
    settings_timezone_location_message_handler,
    settings_timezone_rich_message_handler,
    settings_timezone_text_message_handler,
)
from mitup_bot.handlers.edit_settings.entry import callback_query_settings
from mitup_bot.handlers.edit_settings.enums import ConversationSettingsState
from mitup_bot.keyboards import ButtonConfig
from mitup_bot.models import User
from mitup_bot.monitoring import Feature, MetricKey
from mitup_bot.timezone_api import TimezoneLookupFailure
from mitup_bot.utils import ButtonMessages, CommonMessages, RegistrationMessages, SettingsMessages
from mitup_bot.utils import callbacks as cb
from mitup_bot.views import MitupView, RenderContext, factory
from tests.helpers import MetricAssertions, StubMitupContext, UpdateRequest, log_record
from tests.helpers.stub_db import MockDbSession


def expected_retry_view(lang: str) -> MitupView:
    return MitupView(
        message=RegistrationMessages.TIMEZONE_FAIL.rich(lang=lang),
        menu=[[ButtonConfig(text=ButtonMessages.CANCEL.text(lang=lang), callback_data=cb.CANCEL_SETTINGS)]],
    )


async def test_callback_query_settings_is_called_with_settings_view(
    update: Update, context: StubMitupContext, user_with_settings: User, mock_session: MockDbSession
):
    mock_session.add_object(user_with_settings, "tg_user_id")

    await callback_query_settings(update, context)

    context.api.assert_edit_message_called(
        update, factory.settings_view(RenderContext(lang=user_with_settings.lang), user_with_settings)
    )


async def test_callback_query_timezone_with_correct_view(
    mock_session: MockDbSession,
    update: Update,
    context: StubMitupContext,
    user_with_settings: User,
):
    mock_session.add_object(user_with_settings, "tg_user_id")

    result = await callback_query_timezone(update, context)

    view = factory.change_settings_element_view(
        RenderContext(lang=user_with_settings.lang),
        message=SettingsMessages.TIMEZONE_PROMPT.rich(
            lang=user_with_settings.lang, timezone=user_with_settings.settings.timezone
        ),
    )

    # Issue #174: entering the timezone editor must replace the Settings menu in
    # place, not append a new prompt below it, matching the Timeout and
    # Notification-time editors.
    context.api.assert_edit_message_called(update, view)
    context.api.assert_send_message_not_called()
    assert result == ConversationSettingsState.TIMEZONE


async def test_callback_query_timezone_stores_on_exit(
    mock_session: MockDbSession,
    update: Update,
    context: StubMitupContext,
    user_with_settings: User,
):
    mock_session.add_object(user_with_settings, "tg_user_id")

    await callback_query_timezone(update, context)

    assert context.user_data is not None
    on_exit = context.user_data.registry[ContextId.EDIT_SETTINGS_TIMEZONE].on_exit
    assert on_exit is not None
    assert on_exit.notice is SettingsMessages.TIMEZONE_ON_EXIT
    assert on_exit.lang == user_with_settings.lang
    assert on_exit.cancel_callback == cb.CANCEL_SETTINGS


async def test_callback_query_timezone_without_found_user(
    mock_session: MockDbSession, update: Update, context: StubMitupContext
):
    with pytest.raises(RuntimeError):
        await callback_query_timezone(update, context)


async def test_settings_timezone_message_handler_set_the_correct_timezone_and_view(
    mock_session: MockDbSession,
    update: Update,
    context: StubMitupContext,
    get_timezone_from_api: mock.MagicMock,
    user_with_settings: User,
):
    mock_session.add_object(user_with_settings, "tg_user_id")
    get_timezone_from_api.return_value = cast(Message, update.effective_message).text

    assert update.effective_message is not None
    assert user_with_settings.settings.timezone != update.effective_message.text

    result = await settings_timezone_text_message_handler(update, context)

    mock_session.assert_flushed()
    assert user_with_settings.settings.timezone == update.effective_message.text

    view = factory.settings_view(RenderContext(lang=user_with_settings.lang), user_with_settings).with_context(
        SettingsMessages.TIMEZONE_SUCCESS.rich(
            lang=user_with_settings.lang or "", timezone=update.effective_message.text or ""
        )
    )
    context.api.assert_send_message_called(update, view)
    assert result == ConversationHandler.END


async def test_settings_timezone_message_handler_log_with_incorrect_timezone(
    mock_session: MockDbSession,
    update: Update,
    context: StubMitupContext,
    get_timezone_from_api: mock.MagicMock,
    caplog: pytest.LogCaptureFixture,
    user_with_settings: User,
):
    caplog.set_level(logging.WARNING)
    mock_session.add_object(user_with_settings, "tg_user_id")
    get_timezone_from_api.return_value = TimezoneLookupFailure.ADDRESS_NOT_GEOCODED

    assert update.effective_message is not None

    result = await settings_timezone_text_message_handler(update, context)

    # structlog event string is the LogRecord message; the fields ride along as record attributes.
    # The reason is what stops an ordinary typo reading like a system failure.
    assert log_record(caplog, "Settings step retried").__dict__["reason"] == "address_not_geocoded"
    assert caplog.records[0].__dict__["user_id"] == user_with_settings.db_id

    context.api.assert_send_message_called(update, expected_retry_view(user_with_settings.lang))
    assert result == ConversationSettingsState.TIMEZONE


@pytest.mark.parametrize("update", ([UpdateRequest(location=Location(123.6, 103.5))]), indirect=True)
async def test_edit_timezone_with_location_update_correctly(
    mock_session: MockDbSession,
    update: Update,
    context: StubMitupContext,
    get_location_from_api: mock.MagicMock,
    user_with_settings: User,
):
    mock_session.add_object(user_with_settings, "tg_user_id")
    get_location_from_api.return_value = "Europe/Madrid"

    assert update.effective_message is not None
    assert user_with_settings.settings.timezone != update.effective_message.text

    result = await settings_timezone_location_message_handler(update, context)

    mock_session.assert_flushed()
    assert user_with_settings.settings.timezone == "Europe/Madrid"

    view = factory.settings_view(RenderContext(lang=user_with_settings.lang), user_with_settings).with_context(
        SettingsMessages.TIMEZONE_SUCCESS.rich(lang=user_with_settings.lang, timezone="Europe/Madrid")
    )
    context.api.assert_send_message_called(update, view)
    assert result == ConversationHandler.END


@pytest.mark.parametrize("update", ([UpdateRequest(location=Location(123.6, 103.5))]), indirect=True)
async def test_edit_timezone_location_log_excludes_coordinates(
    mock_session: MockDbSession,
    update: Update,
    context: StubMitupContext,
    get_location_from_api: mock.MagicMock,
    caplog: pytest.LogCaptureFixture,
    user_with_settings: User,
):
    caplog.set_level(logging.WARNING)
    mock_session.add_object(user_with_settings, "tg_user_id")
    get_location_from_api.return_value = TimezoneLookupFailure.COORDINATES_WITHOUT_TIMEZONE

    assert update.effective_message is not None

    result = await settings_timezone_location_message_handler(update, context)

    # Issue #161: the warning must not leak the user's GPS coordinates.
    assert "123.6" not in caplog.text  # latitude
    assert "103.5" not in caplog.text  # longitude
    assert "tried to set a location" not in caplog.text  # old leaking phrase
    # structlog event string is the LogRecord message; the fields ride along as record attributes.
    assert log_record(caplog, "Settings step retried").__dict__["reason"] == "coordinates_without_timezone"
    assert caplog.records[0].__dict__["user_id"] == user_with_settings.db_id

    context.api.assert_send_message_called(update, expected_retry_view(user_with_settings.lang))
    assert result == ConversationSettingsState.TIMEZONE


@pytest.mark.parametrize("update", [UpdateRequest(location=Location(longitude=0.0, latitude=0.68))], indirect=True)
async def test_settings_timezone_location_reprompts_when_google_maps_no_zone(
    mock_session: MockDbSession,
    update: Update,
    context: StubMitupContext,
    user_with_settings: User,
):
    """Open water answers ZERO_RESULTS: the user is asked again and their timezone stays."""
    mock_session.add_object(user_with_settings, "tg_user_id")
    original_timezone = user_with_settings.settings.timezone

    with mock.patch("mitup_bot.timezone_api.timezone_client") as timezone_client_factory:
        timezone_client_factory.return_value.timezone.return_value = {"status": "ZERO_RESULTS"}
        result = await settings_timezone_location_message_handler(update, context)

    timezone_client_factory.return_value.timezone.assert_called_once_with((0.68, 0.0))
    context.api.assert_send_message_called(update, expected_retry_view(user_with_settings.lang))
    assert user_with_settings.settings.timezone == original_timezone
    assert result == ConversationSettingsState.TIMEZONE


async def test_settings_timezone_rich_message_reprompts_and_keeps_state(
    mock_session: MockDbSession,
    update: Update,
    context: StubMitupContext,
    user_with_settings: User,
    metrics: MetricAssertions,
):
    mock_session.add_object(user_with_settings, "tg_user_id")

    state = await settings_timezone_rich_message_handler(update, context)

    message = SettingsMessages.TIMEZONE_PROMPT.rich(
        lang=user_with_settings.lang, timezone=user_with_settings.settings.timezone
    )
    expected = factory.change_settings_element_view(
        RenderContext(lang=user_with_settings.lang), message=message
    ).with_context(CommonMessages.RICH_MESSAGE_NOT_SUPPORTED.rich(lang=user_with_settings.lang))
    context.api.assert_send_message_called(update, expected)
    assert state == ConversationSettingsState.TIMEZONE
    metrics.assert_emitted(name=MetricKey.COUNT, dimensions={"Feature": str(Feature.RICH_MESSAGE)})
