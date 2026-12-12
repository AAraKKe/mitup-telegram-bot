from unittest import mock

import pytest
from telegram import Update

from mitup_bot.custom_context import ContextId, MitupContext
from mitup_bot.handlers.meeting.edit.edit_meeting_description import edit_description_meeting_message_handler
from mitup_bot.handlers.meeting.edit.edit_meeting_title import edit_title_meeting_message_handler
from mitup_bot.handlers.messages import filter_messages_without_text, rich_message_handler
from mitup_bot.models import MeetingCounts, User
from mitup_bot.models.users import UserStatus
from mitup_bot.monitoring import Feature, MetricKey
from mitup_bot.translations import SUPPORTED_LANGUAGES
from mitup_bot.utils import CommonMessages, MeetingEditContentMessages
from mitup_bot.utils import callbacks as cb
from mitup_bot.views import RenderContext, factory
from mitup_bot.views import meeting as meeting_views
from tests.helpers import MetricAssertions, StubMitupContext, UpdateRequest
from tests.helpers.stub_db import MockDbSession


async def test_filter_messages_without_text_handler_with_correct_view(
    update: Update, context: StubMitupContext, user_with_settings: User, mock_session: MockDbSession
):
    mock_session.add_object(user_with_settings, "tg_user_id")

    result = await filter_messages_without_text(update, context)

    context.api.assert_send_message_called(
        update, factory.main_menu_view(RenderContext(lang=user_with_settings.lang), counts=MeetingCounts(0, 0, 0))
    )
    assert result == -1


@pytest.mark.parametrize("update", ([UpdateRequest(callback_query=True)]), indirect=True)
async def test_edit_title_message_handler_update_the_title_and_send_correct_view(
    mock_session: MockDbSession, update: Update, context: mock.MagicMock, user_with_settings: User
):
    assert context.user_data is not None
    context.store_meeting_id(ContextId.EDIT_MEETING_TITLE, 1)

    # The handler resolves the acting user to decide, through `guards.meeting`, that the meeting the
    # conversation carries is theirs to edit.
    mock_session.add_object(user_with_settings, "tg_user_id")
    meeting = user_with_settings.meetups[0]
    mock_session.add_object(meeting, "id")

    assert update.effective_message is not None
    assert meeting.description != update.effective_message.text

    await edit_title_meeting_message_handler(update, context)

    assert ContextId.EDIT_MEETING_TITLE not in context.user_data.registry

    assert meeting.title == update.effective_message.text

    context.api.assert_send_message_called(update, meeting_views.owner_view(meeting))


@pytest.mark.parametrize("update", ([UpdateRequest(callback_query=True)]), indirect=True)
async def test_edit_description_message_handler_update_the_description_and_send_correct_view(
    mock_session: MockDbSession, update: Update, context: MitupContext, user_with_settings: User
):
    assert context.user_data is not None
    context.store_meeting_id(ContextId.EDIT_MEETING_DESCRIPTION, 1)

    # The handler resolves the acting user to decide, through `guards.meeting`, that the meeting the
    # conversation carries is theirs to edit.
    mock_session.add_object(user_with_settings, "tg_user_id")
    meeting = user_with_settings.meetups[0]
    mock_session.add_object(meeting, "id")

    assert update.effective_message is not None
    assert meeting.description != update.effective_message.text

    await edit_description_meeting_message_handler(update, context)

    assert ContextId.EDIT_MEETING_DESCRIPTION not in context.user_data.registry

    assert meeting.description == update.effective_message.text

    context.api.assert_send_message_called(update, meeting_views.owner_view(meeting))


async def test_filter_messages_without_text_shows_main_menu_when_no_on_exit_is_set(
    update: Update, context: MitupContext, user_with_settings: User, mock_session: MockDbSession
):
    mock_session.add_object(user_with_settings, "tg_user_id")

    assert context.user_data is not None

    context.store_meeting_id(ContextId.EDIT_MEETING_TITLE, 1)

    assert context.user_data.registry[ContextId.EDIT_MEETING_TITLE].meeting_id == 1
    await filter_messages_without_text(update, context)

    assert context.user_data.registry == {}


async def test_rich_message_handler_replies_with_main_menu_and_emits_metric(
    update: Update,
    context: StubMitupContext,
    user_with_settings: User,
    mock_session: MockDbSession,
    metrics: MetricAssertions,
):
    mock_session.add_object(user_with_settings, "tg_user_id")

    assert context.user_data is not None
    context.store_meeting_id(ContextId.EDIT_MEETING_TITLE, 1)

    result = await rich_message_handler(update, context)

    # Idle path: the not-supported notice rides on top of the main menu so the user is never stranded.
    expected = factory.main_menu_view(
        RenderContext(lang=user_with_settings.lang), counts=MeetingCounts(0, 0, 0)
    ).with_context(CommonMessages.RICH_MESSAGE_NOT_SUPPORTED.rich(lang=user_with_settings.lang))
    context.api.assert_send_message_called(update, expected)
    assert result is None
    assert context.user_data.registry == {}
    metrics.assert_emitted(name=MetricKey.COUNT, dimensions={"Feature": str(Feature.RICH_MESSAGE)})


async def test_rich_message_handler_offers_setup_to_someone_not_onboarded(
    update: Update, context: StubMitupContext, user_with_settings: User, mock_session: MockDbSession
):
    user_with_settings.status = UserStatus.JOINED_ONLY
    mock_session.add_object(user_with_settings, "tg_user_id")

    await rich_message_handler(update, context)

    lang = user_with_settings.lang
    notice = CommonMessages.RICH_MESSAGE_NOT_SUPPORTED.rich(lang=lang)
    context.api.assert_send_message_called(update, factory.setup_offer_view(lang).with_context(notice))


async def test_filter_messages_without_text_shows_on_exit_prompt_when_active_context_has_on_exit(
    update: Update, context: MitupContext, user_with_settings: User, mock_session: MockDbSession
):
    mock_session.add_object(user_with_settings, "tg_user_id")

    assert context.user_data is not None

    cancel_callback = cb.EDIT_MEETING_CANCEL.with_id(1)
    # The notice answers in the language it was stored with, the meeting's own on an edit flow.
    notice_lang = next(code for code in SUPPORTED_LANGUAGES if code != user_with_settings.lang)
    context.store_meeting_id(ContextId.EDIT_MEETING_TITLE, 1)
    context.store_on_exit(
        ContextId.EDIT_MEETING_TITLE, MeetingEditContentMessages.TITLE_ON_EXIT, cancel_callback, lang=notice_lang
    )

    result = await filter_messages_without_text(update, context)

    context.api.assert_send_message_called(
        update,
        factory.conversation_interrupted_view(
            RenderContext(lang=notice_lang),
            notice=MeetingEditContentMessages.TITLE_ON_EXIT,
            cancel_callback=cancel_callback,
        ),
    )
    assert result is None
    assert context.user_data.registry[ContextId.EDIT_MEETING_TITLE].meeting_id == 1
