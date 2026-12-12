import pytest
from structlog.testing import capture_logs
from telegram import Chat, Update

import mitup_bot.utils.callbacks as cb
from mitup_bot.acquisition import SHARED_CARD_SOURCE
from mitup_bot.handlers.meeting.enums import MeetingHandlerId
from mitup_bot.models import JoinedUsers, User, utils
from mitup_bot.models.joined_users import JOINED_USERS_UNIQUE_CONSTRAINT
from mitup_bot.models.users import UserStatus
from mitup_bot.monitoring import Feature, MetricKey, MetricsClient, MetricUnit
from mitup_bot.utils.messages import MeetingDisplayMessages, MeetingJoinMessages, PrivacyMessages
from mitup_bot.views import MitupView
from mitup_bot.views import factory as views_factory
from mitup_bot.views import meeting as meeting_views
from tests.helpers import (
    AnyFloat,
    HandlerContext,
    MockDbSession,
    StubMitupApp,
    UpdateRequest,
    assert_locked_meetup_select,
    call_handler,
    create_meetup,
    create_message,
    create_user,
    integrity_error,
)
from tests.helpers.constants import (
    DEFAULT_CHAT_ID,
    DEFAULT_INLINE_MESSAGE_ID,
    DEFAULT_MESSAGE_ID,
    DEFAULT_TG_USER_PARAMS,
)
from tests.helpers.fixtures import create_member, create_update, telegram_user_from_user
from tests.helpers.monitoring import MetricAssertions
from tests.helpers.types import ClaimSharedCard


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=cb.JOIN.with_id(1))], indirect=True)
async def test_existing_user_joins_own_meeting(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
    metrics: MetricAssertions,
):
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(user_with_settings.meetups[0])
    meeting = user_with_settings.meetups[0]

    # Before calling the handler, the meeting has no user joined and messages registered
    assert len(meeting.joined_links) == 0
    assert len(meeting.messages) == 0

    # Call the handler
    context, _ = await call_handler(MeetingHandlerId.JOIN, handler_context=handler_context)

    # The user should have joined the meeting
    assert len(meeting.joined_links) == 1
    assert meeting.joined_links[0].user == user_with_settings
    # The user tapped Join in the private chat with the bot, so no message is stored for the meeting
    assert meeting.messages == []
    # Single flush: the savepoint flush inside racy_flush; everything else lands at commit.
    mock_session.assert_flushed()

    # We have emited a feature metric for user joined
    metrics.assert_emitted(name=MetricKey.COUNT, dimensions={"Feature": str(Feature.JOIN_MEETING)})

    # The user has been notified
    context.api.assert_answer_callback_query_called(
        update=handler_context.update,
        text=MeetingJoinMessages.JOIN_SUCCESS.text(lang=user_with_settings.lang),
        show_alert=False,
    )

    # The handler redraws the tapped message itself, so the update of the stored meeting messages skips it
    context.api.assert_edit_message_called(
        update=handler_context.update,
        view=meeting_views.view_for(meeting, user_with_settings),
    )
    context.api.assert_update_meeting_messages_called(meeting=meeting, current_message=None, skip_current=True)


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=cb.JOIN.with_id(1))], indirect=True)
async def test_user_already_join_does_not_join(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
    metrics: MetricAssertions,
):
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(user_with_settings.meetups[0])
    meeting = user_with_settings.meetups[0]
    # The user is already in the meeting
    # Need to provide ids because the id is not added by the ssession without connection
    JoinedUsers(meetup=meeting, user=user_with_settings, meetup_id=meeting.id, user_id=user_with_settings.id)
    assert len(meeting.joined_links) == 1
    assert len(meeting.messages) == 0

    context, _ = await call_handler(MeetingHandlerId.JOIN, handler_context=handler_context)

    assert len(meeting.joined_links) == 1
    # A message in the private chat with the bot is never stored for the meeting
    assert meeting.messages == []
    # No explicit flush: nothing racy was inserted and the rest lands at commit.
    mock_session.assert_not_flushed()

    # No feature metric has been emitted
    metrics.assert_not_emitted(name=MetricKey.COUNT, dimensions={"Feature": str(Feature.JOIN_MEETING)})

    # The user has been notified
    context.api.assert_answer_callback_query_called(
        update=handler_context.update,
        text=MeetingJoinMessages.JOIN_ALREADY_JOINED.text(lang=user_with_settings.lang),
        show_alert=False,
    )


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=cb.JOIN.with_id(1))], indirect=True)
async def test_concurrent_duplicate_join_is_idempotent_noop(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
    metrics: MetricAssertions,
):
    """A join that slips past the Python fast path but collides with the (user_id, meetup_id) unique
    constraint is reported as "already joined": no fault, no double feature metric, and the message the
    user tapped is still redrawn."""
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(user_with_settings.meetups[0])
    meeting = user_with_settings.meetups[0]

    # The user is NOT recorded as joined in the loaded Python state, so the fast path lets the join
    # through; the clash only surfaces when racy_flush's savepoint flush hits the DB constraint.
    mock_session.flush.side_effect = integrity_error(JOINED_USERS_UNIQUE_CONSTRAINT)

    assert len(meeting.messages) == 0

    context, _ = await call_handler(MeetingHandlerId.JOIN, handler_context=handler_context)

    # The user tapped Join in the private chat with the bot, so no message is stored for the meeting
    assert meeting.messages == []
    # Only racy_flush's savepoint flush ran (and raised the clash).
    mock_session.assert_flushed()

    # No feature metric for a membership that was not actually inserted, and no fault raised — the
    # clash is an expected, handled outcome.
    metrics.assert_not_emitted(name=MetricKey.COUNT, dimensions={"Feature": str(Feature.JOIN_MEETING)})
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1.0)

    # The user is told they are already joined.
    context.api.assert_answer_callback_query_called(
        update=handler_context.update,
        text=MeetingJoinMessages.JOIN_ALREADY_JOINED.text(lang=user_with_settings.lang),
        show_alert=False,
    )

    # The stored meeting messages are still updated
    context.api.assert_update_meeting_messages_called(meeting=meeting, current_message=None, skip_current=True)


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=cb.JOIN.with_id(1))], indirect=True)
async def test_join_loads_meeting_with_row_lock(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
):
    """Wiring guard for the per-meeting mutex (#187): the join/leave path must load the meeting
    with by_id(for_update=True). The actual serialization behavior is covered on real Postgres in
    tests/models/db_behavior/test_meeting_row_locks.py; this only pins the call site so a refactor
    cannot silently drop the lock."""
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(user_with_settings.meetups[0])

    await call_handler(MeetingHandlerId.JOIN, handler_context=handler_context)

    assert_locked_meetup_select(mock_session)


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=cb.JOIN.with_id(1))], indirect=True)
async def test_join_redraws_an_already_stored_bot_chat_message_only_once(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
    metrics: MetricAssertions,
):
    """The handler redraws the message itself, stores no second copy of it, and the update of the
    stored meeting messages skips it."""
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(user_with_settings.meetups[0])
    meeting = user_with_settings.meetups[0]

    # Pre-populate a message that matches the update's effective_message.message_id (default 123)
    existing_message = create_message(
        meetup_id=meeting.db_id,
        message_id=DEFAULT_MESSAGE_ID,
        chat_id=DEFAULT_CHAT_ID,
        inline_message_id=None,
    )
    meeting.messages.append(existing_message)

    assert len(meeting.messages) == 1

    context, _ = await call_handler(MeetingHandlerId.JOIN, handler_context=handler_context)

    # No new message was created — the existing one is reused
    assert len(meeting.messages) == 1
    # Single flush: the savepoint flush inside racy_flush; everything else lands at commit.
    mock_session.assert_flushed()

    metrics.assert_emitted(name=MetricKey.COUNT, dimensions={"Feature": str(Feature.JOIN_MEETING)})

    context.api.assert_edit_message_called(
        update=handler_context.update,
        view=meeting_views.view_for(meeting, user_with_settings),
    )
    context.api.assert_update_meeting_messages_called(
        meeting=meeting,
        current_message=existing_message,
        skip_current=True,
    )


async def test_join_from_a_group_card_stores_it_as_a_meeting_message(
    user_with_settings: User,
    mock_session: MockDbSession,
    app: StubMitupApp,
    metrics_client: MetricsClient,
):
    """A card in a group is redrawn by the update of the stored meeting messages, not by the handler."""
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(user_with_settings.meetups[0])
    meeting = user_with_settings.meetups[0]
    group_update = create_update(
        UpdateRequest(callback_query=cb.JOIN.with_id(1)), tg_chat=Chat(id=DEFAULT_CHAT_ID, type=Chat.GROUP)
    )
    group_context = HandlerContext(update=group_update, app=app, metrics_client=metrics_client)

    context, _ = await call_handler(MeetingHandlerId.JOIN, handler_context=group_context)

    assert len(meeting.messages) == 1
    assert meeting.messages[0].chat_id == DEFAULT_CHAT_ID
    assert meeting.messages[0].message_id == DEFAULT_MESSAGE_ID

    context.api.assert_edit_message_not_called()
    context.api.assert_update_meeting_messages_called(
        meeting=meeting,
        current_message=meeting.messages[0],
        skip_current=False,
    )


# from_bot_chat=False: the joining user neither owns nor has joined this private meeting, so the
# card can only have reached them as a shared (inline) message.
@pytest.mark.parametrize(
    "update", [UpdateRequest(callback_query=cb.JOIN.with_id(123), from_bot_chat=False)], indirect=True
)
async def test_user_cannot_join_if_the_meeting_is_full(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
    metrics: MetricAssertions,
    claim_shared_card: ClaimSharedCard,
):
    # The owner carries an id like any meeting loaded from the database: the authorization guard
    # decides ownership and membership off the meeting's own owner and participant rows.
    owner = create_user(id=500, tg_user_id=1, first_name="Owner")
    meeting = create_meetup(id=123, title="My Meeting", max_members=1, waiting_list=False, owner=owner)
    JoinedUsers(user=owner, meetup=meeting)
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(meeting)
    claim_shared_card(meeting)

    context, _ = await call_handler(MeetingHandlerId.JOIN, handler_context=handler_context)

    # The user should not have joined the meeting
    assert len(meeting.joined_links) == 1
    mock_session.assert_not_flushed()

    # No feature metric has been emitted
    metrics.assert_not_emitted(name=MetricKey.COUNT, dimensions={"Feature": str(Feature.JOIN_MEETING)})

    # The user has been notified
    context.api.assert_answer_callback_query_called(
        update=handler_context.update,
        text=MeetingJoinMessages.JOIN_FULL.text(lang=user_with_settings.lang),
        show_alert=False,
    )


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=cb.JOIN.with_id(999))], indirect=True)
async def test_user_join_for_non_existing_meeting(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
    metrics: MetricAssertions,
):
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(user_with_settings.meetups[0])

    context, _ = await call_handler(MeetingHandlerId.JOIN, handler_context=handler_context)

    # No feature metric has been emitted
    metrics.assert_emitted(name=MetricKey.FAULT, value=0.0, times=1)
    metrics.assert_emitted(name=MetricKey.TIME, value=AnyFloat(), unit=MetricUnit.MILLISECONDS, times=1)
    metrics.assert_emitted(name=MetricKey.DB_CONNECTIONS_ORPHANED, value=0, times=1)

    # The user has been notified. The tap happened in the bot's own chat, so the banner that replaces
    # the card is the whole screen and offers the way back to the main menu.
    context.api.assert_edit_message_called(
        update=handler_context.update,
        view=MitupView(
            message=MeetingDisplayMessages.DELETED_BANNER.rich(lang=user_with_settings.lang),
            menu=views_factory.main_menu_back_rows(user_with_settings.lang),
        ),
    )


# from_bot_chat=False: an unregistered user has no bot chat holding this meeting, so the card can
# only have reached them as a shared (inline) message.
@pytest.mark.parametrize(
    "update", [UpdateRequest(callback_query=cb.JOIN.with_id(1), from_bot_chat=False)], indirect=True
)
async def test_non_existent_user_joins_meeting(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
    claim_shared_card: ClaimSharedCard,
):
    # User is not in the database but meeting is
    mock_session.add_object(user_with_settings.meetups[0])
    claim_shared_card(user_with_settings.meetups[0])

    context, _ = await call_handler(MeetingHandlerId.JOIN, handler_context=handler_context)

    # Assert user has been registered
    user = utils.user_from_update(
        handler_context.update, status=UserStatus.JOINED_ONLY, acquisition_source=SHARED_CARD_SOURCE
    )
    mock_session.assert_object_added(user)

    # Message has been updated
    context.api.assert_answer_callback_query_called(
        update=handler_context.update,
        text=MeetingJoinMessages.JOIN_UNREGISTERED.text(user=user.inline_name),
        show_alert=True,
    )


@pytest.mark.parametrize(
    "update", [UpdateRequest(callback_query=cb.JOIN.with_id(1), from_bot_chat=False)], indirect=True
)
async def test_join_from_a_shared_card_stamps_the_new_row_with_that_surface(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
    claim_shared_card: ClaimSharedCard,
):
    """Someone arriving through another user's shared card brings no deep-link payload, so the row
    records the surface that created it instead."""
    mock_session.add_object(user_with_settings.meetups[0])
    claim_shared_card(user_with_settings.meetups[0])

    await call_handler(MeetingHandlerId.JOIN, handler_context=handler_context)

    created_users = [obj for obj in mock_session.objects_added if isinstance(obj, User)]
    assert [created.acquisition_source for created in created_users] == [SHARED_CARD_SOURCE]


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=cb.JOIN.with_id(1))], indirect=True)
async def test_pending_deletion_user_cannot_join(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
    metrics: MetricAssertions,
):
    """A marked user tapping Join is rejected with the pending-deletion alert: no membership row
    is created, no second user row is registered, and no meeting message is refreshed."""
    user_with_settings.status = UserStatus.DELETION_REQUESTED
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(user_with_settings.meetups[0])
    meeting = user_with_settings.meetups[0]

    context, _ = await call_handler(MeetingHandlerId.JOIN, handler_context=handler_context)

    assert len(meeting.joined_links) == 0
    mock_session.assert_not_added()
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)
    context.api.assert_answer_callback_query_called(
        update=handler_context.update,
        text=PrivacyMessages.PENDING_DELETION_ALERT.text(lang=user_with_settings.lang),
        show_alert=True,
    )
    context.api.assert_update_meeting_messages_not_called()


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=cb.LEAVE.with_id(1))], indirect=True)
async def test_pending_deletion_user_cannot_leave(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
    metrics: MetricAssertions,
):
    """A marked user tapping Leave gets the same rejection; their membership rows stay untouched
    for the cleanup run to remove."""
    user_with_settings.status = UserStatus.DELETION_REQUESTED
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(user_with_settings.meetups[0])
    meeting = user_with_settings.meetups[0]
    JoinedUsers(meetup=meeting, user=user_with_settings, meetup_id=meeting.id, user_id=user_with_settings.id)

    context, _ = await call_handler(MeetingHandlerId.LEAVE, handler_context=handler_context)

    assert meeting.has_participant(user_with_settings.db_id)
    mock_session.assert_not_added()
    metrics.assert_not_emitted(name=MetricKey.FAULT, value=1)
    context.api.assert_answer_callback_query_called(
        update=handler_context.update,
        text=PrivacyMessages.PENDING_DELETION_ALERT.text(lang=user_with_settings.lang),
        show_alert=True,
    )
    context.api.assert_update_meeting_messages_not_called()


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=cb.LEAVE.with_id(1))], indirect=True)
async def test_user_leaves_meeting(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
    metrics: MetricAssertions,
):
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(user_with_settings.meetups[0])
    meeting = user_with_settings.meetups[0]
    JoinedUsers(meetup=meeting, user=user_with_settings, meetup_id=meeting.id, user_id=user_with_settings.id)

    with capture_logs() as logs:
        context, _ = await call_handler(MeetingHandlerId.LEAVE, handler_context=handler_context)

    # The user is no longer in the meeting
    assert not meeting.has_participant(user_with_settings.db_id)

    # The leave wire form parses through its own callback constant: it must resolve the leave
    # without registering as an alias hit, or the wire-form drain gauge counts every leave tap.
    assert any(entry["event"] == "Meeting leave resolved" for entry in logs)
    assert not [entry for entry in logs if entry["event"] == "Aliased callback wire form used"]

    # We have emited a feature metric for user left
    metrics.assert_emitted(name=MetricKey.COUNT, dimensions={"Feature": str(Feature.LEAVE_MEETING)})

    # The user has been notified
    context.api.assert_answer_callback_query_called(
        update=handler_context.update,
        text=MeetingJoinMessages.LEAVE_SUCCESS.text(lang=user_with_settings.lang),
        show_alert=False,
    )

    # The owner keeps the meeting card after leaving; the handler redraws it itself, so the update
    # of the stored meeting messages skips it
    assert meeting.messages == []
    context.api.assert_edit_message_called(
        update=handler_context.update,
        view=meeting_views.view_for(meeting, user_with_settings),
    )
    context.api.assert_update_meeting_messages_called(meeting=meeting, current_message=None, skip_current=True)


async def test_a_participant_leaving_from_the_bot_chat_gets_the_leave_confirmation_screen(
    user_with_settings: User,
    mock_session: MockDbSession,
    app: StubMitupApp,
    metrics_client: MetricsClient,
):
    """A participant who taps Leave in the private chat with the bot is shown the confirmation
    screen instead of the card, whose Join button a private meeting would refuse them."""
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(user_with_settings.meetups[0])
    meeting = user_with_settings.meetups[0]
    participant = create_member(id=2, tg_user_id=DEFAULT_TG_USER_PARAMS["id"] + 1)
    mock_session.add_object(participant, query_field="tg_user_id")
    JoinedUsers(meetup=meeting, user=participant, meetup_id=meeting.id, user_id=participant.id)
    update = create_update(
        UpdateRequest(callback_query=cb.LEAVE.with_id(1)), tg_user=telegram_user_from_user(participant)
    )
    handler_context = HandlerContext(update=update, app=app, metrics_client=metrics_client)

    context, _ = await call_handler(MeetingHandlerId.LEAVE, handler_context=handler_context)

    assert not meeting.has_participant(participant.db_id)
    assert meeting.messages == []
    context.api.assert_edit_message_called(update=update, view=meeting_views.left_view(meeting, participant.lang))


# from_bot_chat=False: an unregistered user has no bot chat holding this meeting, so the card can
# only have reached them as a shared (inline) message.
@pytest.mark.parametrize(
    "update", [UpdateRequest(callback_query=cb.LEAVE.with_id(1), from_bot_chat=False)], indirect=True
)
async def test_non_existing_user_leaves_meeting(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
    claim_shared_card: ClaimSharedCard,
):
    # User is not in the database but meeting is
    mock_session.add_object(user_with_settings.meetups[0])
    claim_shared_card(user_with_settings.meetups[0])

    context, _ = await call_handler(MeetingHandlerId.LEAVE, handler_context=handler_context)

    # Assert user has been registered
    user = utils.user_from_update(
        handler_context.update, status=UserStatus.JOINED_ONLY, acquisition_source=SHARED_CARD_SOURCE
    )
    mock_session.assert_object_added(user)

    # Message has been updated
    context.api.assert_answer_callback_query_called(
        update=handler_context.update,
        text=MeetingJoinMessages.LEAVE_UNREGISTERED.text(user=user.inline_name),
        show_alert=True,
    )


@pytest.mark.parametrize("update", [UpdateRequest(callback_query=cb.LEAVE.with_id(999))], indirect=True)
async def test_user_leave_for_non_existing_meeting(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
    metrics: MetricAssertions,
):
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(user_with_settings.meetups[0])

    context, _ = await call_handler(MeetingHandlerId.LEAVE, handler_context=handler_context)

    # No feature metric has been emitted
    metrics.assert_emitted(name=MetricKey.FAULT, value=0.0, times=1)
    metrics.assert_emitted(name=MetricKey.TIME, value=AnyFloat(), unit=MetricUnit.MILLISECONDS, times=1)
    metrics.assert_emitted(name=MetricKey.DB_CONNECTIONS_ORPHANED, value=0, times=1)

    # The user has been notified. The tap happened in the bot's own chat, so the banner that replaces
    # the card is the whole screen and offers the way back to the main menu.
    context.api.assert_edit_message_called(
        update=handler_context.update,
        view=MitupView(
            message=MeetingDisplayMessages.DELETED_BANNER.rich(lang=user_with_settings.lang),
            menu=views_factory.main_menu_back_rows(user_with_settings.lang),
        ),
    )


@pytest.mark.parametrize(
    "update", [UpdateRequest(callback_query=cb.LEAVE.with_id(1), from_bot_chat=False)], indirect=True
)
async def test_leave_from_a_shared_card_stores_it_as_a_meeting_message(
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
):
    """A shared card is stored for the meeting the first time somebody taps a button on it."""
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(user_with_settings.meetups[0])
    meeting = user_with_settings.meetups[0]
    # Join the user so they can leave
    JoinedUsers(meetup=meeting, user=user_with_settings, meetup_id=meeting.id, user_id=user_with_settings.id)

    assert len(meeting.messages) == 0

    context, _ = await call_handler(MeetingHandlerId.LEAVE, handler_context=handler_context)

    assert len(meeting.messages) == 1
    assert meeting.messages[0].inline_message_id == DEFAULT_INLINE_MESSAGE_ID
    # No explicit flush on the leave path: the removal lands at commit.
    mock_session.assert_not_flushed()

    # The update of the stored meeting messages redraws the card; the handler does not edit it
    context.api.assert_edit_message_not_called()
    context.api.assert_update_meeting_messages_called(
        meeting=meeting,
        current_message=meeting.messages[0],
        skip_current=False,
    )


@pytest.mark.parametrize(
    "update, handler_id",
    [
        (UpdateRequest(callback_query=cb.JOIN.with_id(50)), MeetingHandlerId.JOIN),
        (UpdateRequest(callback_query=cb.LEAVE.with_id(50)), MeetingHandlerId.LEAVE),
    ],
    indirect=["update"],
    ids=["join", "leave"],
)
async def test_action_on_inactive_meeting_shows_finished_message(
    update: Update,
    handler_id: MeetingHandlerId,
    user_with_settings: User,
    mock_session: MockDbSession,
    handler_context: HandlerContext,
):
    inactive_meeting = create_meetup(id=50, title="Past Meeting", active=False, owner=user_with_settings)
    mock_session.add_object(user_with_settings, query_field="tg_user_id")
    mock_session.add_object(inactive_meeting)

    context, _ = await call_handler(handler_id, handler_context=handler_context)

    # The "meeting has finished" banner replaces the card, with the main-menu row the bot chat gets
    context.api.assert_edit_message_called(
        update=handler_context.update,
        view=MitupView(
            message=MeetingDisplayMessages.FINISHED_BANNER.rich(lang=inactive_meeting.lang),
            menu=views_factory.main_menu_back_rows(inactive_meeting.lang),
        ),
    )

    # The tap is answered once with no text, and no join/leave operation was performed
    context.api.assert_answer_callback_query_called(handler_context.update, text="", show_alert=False)
    context.api.assert_method_just_called("update_meeting_messages", times=0)
