import datetime as dt
import logging
from collections.abc import Callable
from functools import partial
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from telegram import Update
from telegram.ext import ExtBot

from mitup_bot import bot_links, views
from mitup_bot.acquisition import INVITE_KIND
from mitup_bot.api_wrapper import CALLBACK_QUERY_TEXT_LIMIT, build_api
from mitup_bot.card_refresh import RefreshQueue
from mitup_bot.custom_context import ContextId
from mitup_bot.handlers.meeting.enums import ConversationInviteState, MeetingHandlerId
from mitup_bot.handlers.meeting.invite_users import INVITE_LINK_EVENT
from mitup_bot.handlers.start_payload import parse_start_payload
from mitup_bot.invite_link import verify_invite_token
from mitup_bot.models import MeetingCounts, Meetup, User
from mitup_bot.models.joined_users import JOINED_USERS_UNIQUE_CONSTRAINT
from mitup_bot.models.users import UserStatus
from mitup_bot.monitoring import Feature
from mitup_bot.monitoring.metric_keys import MetricKey
from mitup_bot.utils import MeetingDisplayMessages, MeetingInviteMessages, MeetingJoinMessages
from mitup_bot.utils import callbacks as cb
from mitup_bot.views import MitupView, RenderContext
from mitup_bot.views import factory as views_factory
from mitup_bot.views import meeting as meeting_views
from tests.helpers import (
    MockApi,
    MockDbSession,
    UpdateRequest,
    assert_locked_meetup_select,
    call_handler,
    create_joined_link,
    create_meetup,
    create_user,
    integrity_error,
)
from tests.helpers.constants import DEFAULT_MESSAGE_ID
from tests.helpers.conversation import ConversationStep, ConversationTester
from tests.helpers.handler_context import HandlerContext
from tests.helpers.logs import log_record
from tests.helpers.monitoring import MetricAssertions, make_test_metrics_client
from tests.helpers.rich_transport import rich_calls
from tests.helpers.types import ClaimSharedCard

MEETING_ID = 999
# The token `create_bot_config` stashes, from which the link signing key is derived.
TEST_BOT_TOKEN = SecretStr("test-token")


@pytest.fixture
def meeting() -> Meetup:
    return create_meetup(
        id=MEETING_ID,
        title="Test Meeting",
        description="Meeting to invite people",
        invitation=True,
    )


def setup_db(mock_session: MockDbSession, user: User, meeting: Meetup):
    mock_session.add_user(user)
    mock_session.add_object(meeting, "id")
    user.meetups.append(meeting)


def setup_inviter(mock_session: MockDbSession, user: User, meeting: Meetup, owner_id: int) -> User:
    """Wire `user` up as the acting inviter, owning the meeting or merely participating in it.

    A non-owner only reaches the invite button in their bot chat by holding the meeting card there,
    which the joined-meetings screen renders for participants, so the non-owner case joins them to
    the meeting instead of leaving them unrelated to it.
    """
    if owner_id == 123:
        owner = user
    else:
        owner = create_user(id=owner_id, tg_user_id=owner_id, first_name="Other owner")
        mock_session.add_user(user)
        create_joined_link(user=user, meetup=meeting)
    setup_db(mock_session, owner, meeting)
    return owner


@pytest.mark.parametrize(
    "update", [UpdateRequest(callback_query=cb.INVITE.with_id(MEETING_ID), from_bot_chat=True)], indirect=True
)
async def test_invite_in_the_bot_chat_starts_the_conversation_directly(
    handler_context: HandlerContext,
    user_with_settings: User,
    mock_session: MockDbSession,
    meeting: Meetup,
):
    setup_db(mock_session, user_with_settings, meeting)

    context, state = await call_handler(MeetingHandlerId.INVITE_USERS_CONVERSATION, handler_context=handler_context)

    expected_view = views.factory.request_information_with_cancel_view(
        RenderContext(lang=user_with_settings.lang),
        message=MeetingInviteMessages.PROMPT.rich(lang=user_with_settings.lang),
        callback_data=cb.CANCEL_INVITE_USER.with_id(MEETING_ID),
    )
    assert state is ConversationInviteState.NAME
    context.api.assert_send_message_to_user_called(user_with_settings, expected_view)
    context.api.assert_method_just_called("answer_callback_query", times=0)


async def test_invite_with_id_of_meeting_does_not_exist(
    conversation: ConversationTester,
    user_with_settings: User,
    mock_session: MockDbSession,
):
    """The invite button on a card whose meeting is gone gets the same answer join and leave give it.

    The conversation runs in the bot's own chat, so the banner that replaces the card there carries the
    main-menu row: it is the whole screen the user is left looking at.
    """
    mock_session.add_user(user_with_settings)
    steps = [
        ConversationStep.callback(cb.INVITE.with_id(MEETING_ID)),
    ]

    result = await conversation.run(
        handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION,
        steps=steps,
    )

    result.last_context.api.assert_edit_message_called(
        update=result.last_context.get_update(),
        view=MitupView(
            message=MeetingDisplayMessages.DELETED_BANNER.rich(lang=user_with_settings.lang),
            menu=views_factory.main_menu_back_rows(user_with_settings.lang),
        ),
    )


async def test_invite_users_ask_for_name(
    mock_session: MockDbSession,
    user_with_settings: User,
    conversation: ConversationTester,
    meeting: Meetup,
):
    setup_db(mock_session, user_with_settings, meeting)

    # These are the steps for the conversation when asking for a name
    steps = [
        ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
        ConversationStep.message("Bruce Wayne", expected_state=ConversationInviteState.CONFIRMATION),
    ]

    result = await conversation.run(
        handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION,
        steps=steps,
    )

    callback_step = result.get_step(0)
    message_step = result.get_step(1)

    assert callback_step.state is ConversationInviteState.NAME
    assert message_step.state is ConversationInviteState.CONFIRMATION

    # User has been asked to confirm the name
    expected_view = views_factory.confirmation_view(
        RenderContext(lang=user_with_settings.lang),
        message=MeetingInviteMessages.CONFIRMATION.rich(
            lang=user_with_settings.lang, name="Bruce Wayne", meeting_title=meeting.title
        ),
        confirm_callback_data=cb.CONFIRM_INVITE_USER.with_id(MEETING_ID),
        decline_callback_data=cb.CANCEL_INVITE_USER.with_id(MEETING_ID),
    )

    message_step.context.api.assert_send_message_to_user_called(
        user_with_settings,
        expected_view,
    )

    # The name has been stored in the user data
    with message_step.context.text(ContextId.INVITE_USERS) as text:
        assert text == "Bruce Wayne"


@pytest.mark.parametrize(
    "owner_id",
    [123, 456],
    ids=["by_owner", "by_other_user"],
)
async def test_cancel_name_request(
    mock_session: MockDbSession,
    user_with_settings: User,
    conversation: ConversationTester,
    owner_id: int,
    meeting: Meetup,
):
    setup_inviter(mock_session, user_with_settings, meeting, owner_id)

    # These are the steps for the conversation when cancelling the name request
    steps = [
        ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
        ConversationStep.callback(cb.CANCEL_INVITE_USER.with_id(MEETING_ID)),
    ]

    result = await conversation.run(
        handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION,
        steps=steps,
    )

    callback_step = result.get_step(0)
    cancel_step = result.get_step(1)

    assert callback_step.state is ConversationInviteState.NAME
    assert cancel_step.state is None  # Conversation has ended

    message = MeetingInviteMessages.CANCELED.rich(lang=user_with_settings.lang)

    # Owners are returned to their meeting; everyone else lands on the main menu
    if owner_id == 123:
        expected_view = meeting_views.view_for(meeting, user_with_settings).with_context(message)
    else:
        expected_view = views.factory.main_menu_view(
            RenderContext(lang=user_with_settings.lang), message=message, counts=MeetingCounts(0, 0, 0)
        )

    cancel_step.context.api.assert_edit_message_called(
        update=cancel_step.context.get_update(),
        view=expected_view,
    )


@pytest.mark.parametrize(
    "owner_id",
    [123, 456],
    ids=["by_owner", "by_other_user"],
)
async def test_complete_user_invitation(
    mock_session: MockDbSession,
    user_with_settings: User,
    conversation: ConversationTester,
    owner_id: int,
    meeting: Meetup,
):
    setup_inviter(mock_session, user_with_settings, meeting, owner_id)

    # These are the steps for the full conversation of inviting a user
    steps = [
        ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
        ConversationStep.message("Bruce Wayne", expected_state=ConversationInviteState.CONFIRMATION),
        ConversationStep.callback(cb.CONFIRM_INVITE_USER.with_id(MEETING_ID)),
    ]

    result = await conversation.run(
        handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION,
        steps=steps,
    )

    confirm_context = result.last_context

    # User has been sent confirmation of the invitation
    # With the proper view depending on who invited the user
    expected_view = meeting_views.owner_view(meeting) if owner_id == 123 else meeting_views.external_view(meeting)
    expected_view = expected_view.with_context(
        MeetingInviteMessages.SUCCESS.rich(
            lang=user_with_settings.lang, name="Bruce Wayne", meeting_title=meeting.title
        )
    )

    confirm_context.api.assert_edit_message_called(confirm_context.get_update(), expected_view)

    # The meeting now has one invited user, alongside whatever membership the inviter already had
    invited_links = [link for link in meeting.joined_links if link.invited_by is not None]
    assert len(invited_links) == 1
    invited_link = invited_links[0]
    assert invited_link.user.first_name == "Bruce Wayne"
    assert invited_link.invited_by is not None
    assert invited_link.invited_by.id == user_with_settings.id


INVITE_STEPS = [
    ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
    ConversationStep.message("Bruce Wayne", expected_state=ConversationInviteState.CONFIRMATION),
    ConversationStep.callback(cb.CONFIRM_INVITE_USER.with_id(MEETING_ID)),
]


@pytest.mark.parametrize("waiting_list", [False, True], ids=["guest_list", "waiting_list"])
async def test_inviter_not_on_the_meeting_is_left_without_its_card(
    mock_session: MockDbSession,
    user_with_settings: User,
    conversation: ConversationTester,
    meeting: Meetup,
    caplog: pytest.LogCaptureFixture,
    waiting_list: bool,
):
    """An inviter who neither owns nor joined the meeting gets a confirmation with only the Main menu button."""
    caplog.set_level(logging.INFO)
    owner = create_user(id=456, tg_user_id=456, first_name="Other owner")
    mock_session.add_user(user_with_settings)
    setup_db(mock_session, owner, meeting)
    # Being public is what lets a card of this meeting authorize a caller with no part in it.
    meeting.public = True
    if waiting_list:
        fill_meeting(meeting)
        meeting.waiting_list = True

    result = await conversation.run(handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION, steps=INVITE_STEPS)

    confirm_context = result.last_context
    lang = user_with_settings.lang
    confirm_context.api.assert_edit_message_called(
        confirm_context.get_update(),
        meeting_views.invitation_recorded_view(meeting, lang, "Bruce Wayne", waiting_list=waiting_list),
    )
    edited_view = confirm_context.api.call_args("edit_message").kwargs["view"]
    assert edited_view.menu == views_factory.main_menu_back_rows(lang)

    [invited_link] = meeting.joined_links
    assert invited_link.user.first_name == "Bruce Wayne"
    assert invited_link.invited_by is user_with_settings
    assert invited_link.is_waiting_list is waiting_list
    assert log_record(caplog, "Meeting invitation confirmed").__dict__["destination"] == "invitation_recorded"


@pytest.mark.parametrize(
    ("waiting_list", "count"),
    [(False, "<b>Participants</b> · 1 of 20"), (True, "Waiting list · 1")],
    ids=["guest_list", "waiting_list"],
)
async def test_a_confirmed_invite_refreshes_the_card_shared_in_a_chat(
    mock_session: MockDbSession,
    user_with_settings: User,
    conversation: ConversationTester,
    meeting: Meetup,
    claim_shared_card: ClaimSharedCard,
    monkeypatch: pytest.MonkeyPatch,
    waiting_list: bool,
    count: str,
):
    """The confirm step runs on the real api and hands the cards to the refresh queue, as the bot runs it:
    the handler sends only the inviter's screen, and the worker draws the shared card."""
    setup_db(mock_session, user_with_settings, meeting)
    if waiting_list:
        fill_meeting(meeting)
        meeting.waiting_list = True
    card = claim_shared_card(meeting)
    await conversation.run(handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION, steps=INVITE_STEPS[:2])
    bot, worker_bot = AsyncMock(spec=ExtBot), AsyncMock(spec=ExtBot)
    queue = RefreshQueue(build_api(worker_bot), make_test_metrics_client())
    api = build_api(bot)
    api.refresh_queue = queue
    monkeypatch.setattr("tests.helpers.context.MockApi", lambda: api)

    await conversation.run(handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION, steps=INVITE_STEPS[2:])
    (inviter_screen,) = rich_calls(bot)
    await queue.run_next()

    (shared_card,) = rich_calls(worker_bot)
    assert inviter_screen.message_id == DEFAULT_MESSAGE_ID
    assert "Bruce Wayne" in inviter_screen.html
    assert shared_card.inline_message_id == card.inline_message_id
    assert "Bruce Wayne" in shared_card.html
    assert count in shared_card.html


async def test_inviter_on_the_waiting_list_keeps_the_meeting_card(
    mock_session: MockDbSession,
    user_with_settings: User,
    conversation: ConversationTester,
    meeting: Meetup,
    caplog: pytest.LogCaptureFixture,
):
    """A place on the waiting list counts as being on the meeting, so the card stays."""
    caplog.set_level(logging.INFO)
    owner = create_user(id=456, tg_user_id=456, first_name="Other owner")
    mock_session.add_user(user_with_settings)
    create_joined_link(user=user_with_settings, meetup=meeting, is_waiting_list=True)
    setup_db(mock_session, owner, meeting)

    result = await conversation.run(handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION, steps=INVITE_STEPS)

    confirm_context = result.last_context
    expected_view = meeting_views.external_view(meeting).with_context(
        MeetingInviteMessages.SUCCESS.rich(
            lang=user_with_settings.lang, name="Bruce Wayne", meeting_title=meeting.title
        )
    )
    confirm_context.api.assert_edit_message_called(confirm_context.get_update(), expected_view)
    assert log_record(caplog, "Meeting invitation confirmed").__dict__["destination"] == "meeting_view"


async def test_invite_confirm_loads_meeting_with_row_lock(
    mock_session: MockDbSession,
    user_with_settings: User,
    conversation: ConversationTester,
    meeting: Meetup,
):
    """Wiring guard for the per-meeting mutex (#187): only the confirm step must lock the meeting —
    the earlier steps pre-validate unlocked so the lock is never held across the user's typing. The
    serialization behavior is covered on real Postgres in
    tests/models/db_behavior/test_meeting_row_locks.py; this only pins the call site."""
    setup_db(mock_session, user_with_settings, meeting)

    def _isolate_confirm_queries():
        # The earlier steps read the meeting unlocked by design; drop their statements so the
        # assertion below only sees the confirm step's queries.
        mock_session.exec.reset_mock()

    steps = [
        ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
        ConversationStep.message(
            "Bruce Wayne", expected_state=ConversationInviteState.CONFIRMATION, after=_isolate_confirm_queries
        ),
        ConversationStep.callback(cb.CONFIRM_INVITE_USER.with_id(MEETING_ID)),
    ]

    await conversation.run(handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION, steps=steps)

    assert_locked_meetup_select(mock_session)


async def test_concurrent_duplicate_invitation_is_idempotent_noop(
    mock_session: MockDbSession,
    user_with_settings: User,
    conversation: ConversationTester,
    meeting: Meetup,
):
    """When confirming an invitation collides with the (user_id, meetup_id) unique constraint, the
    handler reports "already joined" and ends the conversation instead of emitting a fault."""
    setup_db(mock_session, user_with_settings, meeting)

    def _arm_clash():
        # The confirm step builds the membership row inside racy_flush's savepoint; make its
        # flush raise the uniqueness violation as if a concurrent update already registered
        # the participant.
        mock_session.flush.side_effect = integrity_error(JOINED_USERS_UNIQUE_CONSTRAINT)

    steps = [
        ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
        ConversationStep.message("Bruce Wayne", expected_state=ConversationInviteState.CONFIRMATION, after=_arm_clash),
        ConversationStep.callback(cb.CONFIRM_INVITE_USER.with_id(MEETING_ID)),
    ]

    result = await conversation.run(
        handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION,
        steps=steps,
    )

    confirm_context = result.last_context

    # The inviter is told the user is already joined, and the conversation ends.
    lang = user_with_settings.lang
    confirm_context.api.assert_edit_message_called(
        confirm_context.get_update(),
        views_factory.main_menu_view(
            RenderContext(lang=lang),
            message=MeetingJoinMessages.JOIN_ALREADY_JOINED.rich(lang=lang),
            counts=MeetingCounts(0, 0, 0),
        ),
    )
    assert result.last_state is None

    # The clash is a handled no-op, and the conversation data is cleared.
    assert confirm_context.user_data is not None
    assert len(confirm_context.user_data.registry) == 0

    # Nobody was added, so the shared cards are left alone.
    confirm_context.api.assert_update_meeting_messages_not_called()

    # No fault emitted (the MEETING_FULL fault branch was not taken) and no membership metric counted.
    confirm_metrics = MetricAssertions(confirm_context.metrics)
    confirm_metrics.assert_not_emitted(name=MetricKey.FAULT, value=1.0)
    confirm_metrics.assert_not_emitted(name=MetricKey.COUNT, dimensions={"Feature": str(Feature.JOIN_MEETING)})


@pytest.mark.parametrize(
    "owner_id",
    [123, 456],
    ids=["by_owner", "by_other_user"],
)
async def test_invite_user_decline_confirmation(
    mock_session: MockDbSession,
    user_with_settings: User,
    conversation: ConversationTester,
    owner_id: int,
    meeting: Meetup,
):
    setup_inviter(mock_session, user_with_settings, meeting, owner_id)

    # These are the steps for the conversation when declining the confirmation
    steps = [
        ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
        ConversationStep.message("Bruce Wayne", expected_state=ConversationInviteState.CONFIRMATION),
        ConversationStep.callback(cb.CANCEL_INVITE_USER.with_id(MEETING_ID)),
    ]

    result = await conversation.run(
        handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION,
        steps=steps,
    )

    cancel_context = result.last_context

    message = MeetingInviteMessages.CANCELED.rich(lang=user_with_settings.lang)

    if owner_id == 123:
        expected_view = meeting_views.view_for(meeting, user_with_settings).with_context(message)
    else:
        expected_view = views.factory.main_menu_view(
            RenderContext(lang=user_with_settings.lang), message=message, counts=MeetingCounts(0, 0, 0)
        )

    cancel_context.api.assert_edit_message_called(
        update=cancel_context.get_update(),
        view=expected_view,
    )

    # The meeting has no invited users
    assert [link for link in meeting.joined_links if link.invited_by is not None] == []
    # The user data has been cleared
    assert cancel_context.user_data is not None
    assert len(cancel_context.user_data.registry) == 0


async def test_invite_user_adds_to_the_waiting_list(
    mock_session: MockDbSession,
    user_with_settings: User,
    conversation: ConversationTester,
    meeting: Meetup,
):
    setup_db(mock_session, user_with_settings, meeting)
    meeting.max_members = 1  # Only one member allowed
    meeting.waiting_list = True

    # First, add a participant to fill the meeting
    first_participant = create_user(id=200, tg_user_id=200, first_name="First Participant")
    mock_session.add_user(first_participant)
    meeting.add_participant(first_participant, invited_by=user_with_settings)

    # These are the steps for the conversation of inviting a user who should go to the waiting list
    steps = [
        ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
        ConversationStep.message("Bruce Wayne", expected_state=ConversationInviteState.CONFIRMATION),
        ConversationStep.callback(cb.CONFIRM_INVITE_USER.with_id(MEETING_ID)),
    ]

    result = await conversation.run(
        handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION,
        steps=steps,
    )

    confirm_context = result.last_context

    # User has been sent confirmation of the invitation to the waiting list
    expected_view = meeting_views.owner_view(meeting).with_context(
        MeetingInviteMessages.SUCCESS.rich(
            lang=user_with_settings.lang, name="Bruce Wayne", meeting_title=meeting.title
        )
    )

    confirm_context.api.assert_edit_message_called(confirm_context.get_update(), expected_view)

    # The meeting now has one invited user in the waiting list
    assert len(meeting.joined_links) == 2
    invited_link = meeting.joined_links[1]
    assert invited_link.user.first_name == "Bruce Wayne"
    assert invited_link.invited_by is not None
    assert invited_link.invited_by.id == user_with_settings.id
    assert invited_link.is_waiting_list


def fill_meeting(meeting: Meetup):
    meeting.max_members = 0


def disable_invitations(meeting: Meetup):
    meeting.allow_invitation = False


def deacivate_meeting(meeting: Meetup):
    meeting.active = False


@pytest.mark.parametrize(
    "steps, after_callbacks, expected_message",
    [
        [
            [
                ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
                ConversationStep.message("Bruce Wayne", expected_state=ConversationInviteState.CONFIRMATION),
                ConversationStep.callback(cb.CONFIRM_INVITE_USER.with_id(MEETING_ID)),
            ],
            [None, fill_meeting, None],
            MeetingInviteMessages.MEETING_FULL,
        ],
        [
            [
                ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
                ConversationStep.message("Bruce Wayne", expected_state=ConversationInviteState.CONFIRMATION),
                ConversationStep.callback(cb.CONFIRM_INVITE_USER.with_id(MEETING_ID)),
            ],
            [None, disable_invitations, None],
            MeetingInviteMessages.INVITES_DISABLED,
        ],
    ],
    ids=[
        "full_on_confirmation",
        "disabled_on_confirmation",
    ],
)
async def test_meeting_does_not_accept_invitations_after_conversation_started(
    mock_session: MockDbSession,
    user_with_settings: User,
    conversation: ConversationTester,
    meeting: Meetup,
    steps: list[ConversationStep],
    after_callbacks: list[None | Callable[[Meetup], None]],
    expected_message: MeetingInviteMessages,
):
    setup_db(mock_session, user_with_settings, meeting)

    # Prepare the after callbacks in the steps
    for i, after in enumerate(after_callbacks):
        if after is not None:
            steps[i].after = partial(after, meeting)

    result = await conversation.run(
        handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION,
        steps=steps,
    )

    # In all these cases the user should have been sent to the main menu with the expected message
    final_context = result.last_context
    lang = user_with_settings.lang
    expected_view = views.factory.main_menu_view(
        RenderContext(lang=lang), message=expected_message.rich(lang=lang), counts=MeetingCounts(0, 0, 0)
    )

    final_context.api.assert_method_just_called("answer_callback_query", times=0)
    final_context.api.assert_edit_message_called(
        update=final_context.get_update(),
        view=expected_view,
    )

    assert len(meeting.joined_links) == 0
    assert final_context.user_data is not None
    assert len(final_context.user_data.registry) == 0


@pytest.mark.parametrize(
    "steps, deactivate_after_step",
    [
        [
            [
                ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
                # The rejected step ends the flow, so PTB holds no state for the caller any more.
                ConversationStep.message("Bruce Wayne", expected_state=None),
            ],
            0,
        ],
        [
            [
                ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
                ConversationStep.message("Bruce Wayne", expected_state=ConversationInviteState.CONFIRMATION),
                ConversationStep.callback(cb.CONFIRM_INVITE_USER.with_id(MEETING_ID), expected_state=None),
            ],
            1,
        ],
    ],
    ids=["inactive_on_name_entry", "inactive_on_confirmation"],
)
async def test_meeting_disappears_mid_conversation(
    mock_session: MockDbSession,
    user_with_settings: User,
    conversation: ConversationTester,
    meeting: Meetup,
    steps: list[ConversationStep],
    deactivate_after_step: int,
):
    """A meeting that stops existing while the invite flow runs is answered by the deleted-meeting screen.

    The remaining steps read the meeting id back from the caller's own conversation state, so the
    rejection is the bot-chat one rather than the stale-card banner: a message step has no message of
    ours to replace and gets a fresh reply, the confirmation callback replaces the screen it sits on.

    The rejection aborts the step and the invite flow ends with it — what every guard exception does.
    The screen it lands on navigates out of the flow, so no state may keep claiming the caller's
    next messages; PTB drops the conversation key, which the tester reads back as no state at all.

    The name step opts into the flow context, so its screen also names the invite the user was in the
    middle of; the confirmation step does not, and gets the plain screen.
    """
    setup_db(mock_session, user_with_settings, meeting)
    steps[deactivate_after_step].after = partial(deacivate_meeting, meeting)

    result = await conversation.run(handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION, steps=steps)

    final_context = result.last_context
    update = final_context.get_update()
    lang = user_with_settings.lang
    expected_view = views_factory.deleted_meeting_view(RenderContext(lang=lang))
    if update.callback_query is not None:
        final_context.api.assert_edit_message_called(update=update, view=expected_view)
    else:
        final_context.api.assert_send_message_called(
            update=update,
            view=expected_view.with_footnote(MeetingInviteMessages.FLOW_CONTEXT.rich(lang=lang)),
        )

    assert len(meeting.joined_links) == 0


@pytest.mark.parametrize(
    "update",
    [
        UpdateRequest(callback_query=cb.INVITE.with_id(MEETING_ID), from_bot_chat=False),
    ],
    indirect=True,
)
async def test_invite_on_finished_meeting_replaces_the_card(
    handler_context: HandlerContext,
    user_with_settings: User,
    mock_session: MockDbSession,
    meeting: Meetup,
):
    """A card whose meeting has finished is replaced by the finished banner, as join and leave do."""
    setup_db(mock_session, user_with_settings, meeting)
    deacivate_meeting(meeting)

    context, _ = await call_handler(MeetingHandlerId.INVITE_USERS_CONVERSATION, handler_context=handler_context)

    context.api.assert_edit_message_called(
        update=handler_context.update,
        view=MitupView(message=MeetingDisplayMessages.FINISHED_BANNER.rich(lang=meeting.lang), menu=[]),
    )


@pytest.mark.parametrize(
    "update",
    [
        UpdateRequest(callback_query=cb.INVITE.with_id(MEETING_ID), from_bot_chat=False),
        UpdateRequest(callback_query=cb.INVITE.with_id(MEETING_ID), from_bot_chat=True),
    ],
    indirect=True,
    ids=["shared_card", "bot_chat"],
)
@pytest.mark.parametrize(
    "meeting_modifier, expected_message",
    [
        [disable_invitations, MeetingInviteMessages.INVITES_DISABLED],
        [fill_meeting, MeetingInviteMessages.MEETING_FULL],
    ],
    ids=[
        "invitations_disabled",
        "meeting_full",
    ],
)
async def test_meeting_not_allowing_invitations_on_callback_query(
    handler_context: HandlerContext,
    user_with_settings: User,
    mock_session: MockDbSession,
    meeting: Meetup,
    meeting_modifier: Callable[[Meetup], None],
    expected_message: MeetingInviteMessages,
):
    setup_db(mock_session, user_with_settings, meeting)
    meeting_modifier(meeting)

    context, state = await call_handler(MeetingHandlerId.INVITE_USERS_CONVERSATION, handler_context=handler_context)

    assert state is None
    context.api.assert_answer_callback_query_called(
        update=handler_context.update,
        text=expected_message.text(lang=user_with_settings.lang),
        show_alert=True,
    )
    context.api.assert_method_just_called("send_message_to_user", times=0)


@pytest.mark.parametrize(
    "message",
    [
        MeetingInviteMessages.INVITES_DISABLED,
        MeetingInviteMessages.MEETING_FULL,
    ],
    ids=["invitations_disabled", "meeting_full"],
)
def test_invite_alert_copy_renders_as_plain_text(lang: str, message: MeetingInviteMessages):
    """These two invite messages are also shown as callback-query alerts.

    Telegram renders an alert as plain text and caps it at 200 characters, and the api wrapper
    refuses to send one carrying entities, so a formatting tag here reaches the caller as a fault
    instead of the alert. Both properties come from whichever translation is rendered, so they are
    asserted per language: a tag or an overlong string in a single catalog breaks that language
    alone and nothing in English would show it.
    """
    # `text` refuses any message that renders with formatting, so the call standing at all is what
    # asserts this translation carries none.
    rendered = message.text(lang=lang)

    assert len(rendered) <= CALLBACK_QUERY_TEXT_LIMIT


@pytest.mark.parametrize(
    "update",
    [
        UpdateRequest(callback_query=cb.INVITE.with_id(MEETING_ID), from_bot_chat=False),
    ],
    indirect=True,
)
@pytest.mark.parametrize(
    "meeting_modifier, expected_message, expected_reason",
    [
        [disable_invitations, MeetingInviteMessages.INVITES_DISABLED, "invitations_disabled"],
        [fill_meeting, MeetingInviteMessages.MEETING_FULL, "meeting_full"],
    ],
    ids=["invitations_disabled", "meeting_full"],
)
async def test_invite_rejection_alert_is_sendable_plain_text(
    handler_context: HandlerContext,
    user_with_settings: User,
    mock_session: MockDbSession,
    meeting: Meetup,
    caplog: pytest.LogCaptureFixture,
    meeting_modifier: Callable[[Meetup], None],
    expected_message: MeetingInviteMessages,
    expected_reason: str,
):
    """The rejection reaches `answer_callback_query` as a `str`, which is what makes it sendable.

    `MockApi` stands in for the api wrapper here, so it accepts whatever the handler hands it; the
    wrapper itself rejects a `FormattedText` with entities. Asserting the argument's type is what
    ties the two together, since a plain `str` cannot trip that check whatever the copy says.

    The line naming why the invitation was blocked is asserted alongside it: the alert tells the
    caller, and `reason` is the only thing that tells us which of the two rules stopped them.
    """
    caplog.set_level(logging.INFO)
    setup_db(mock_session, user_with_settings, meeting)
    meeting_modifier(meeting)

    context, _ = await call_handler(MeetingHandlerId.INVITE_USERS_CONVERSATION, handler_context=handler_context)

    answered = context.api.call_args("answer_callback_query").kwargs
    assert isinstance(answered["text"], str)
    assert answered["text"] == expected_message.text(lang=user_with_settings.lang)
    assert answered["show_alert"] is True

    record = log_record(caplog, "Meeting invitation blocked")
    assert record.__dict__["reason"] == expected_reason
    assert record.__dict__["step"] == "entry"


@pytest.mark.parametrize(
    "update",
    [UpdateRequest(callback_query=cb.CANCEL_INVITE_USER.with_id(MEETING_ID))],
    indirect=True,
)
@pytest.mark.parametrize(
    "owner_id",
    [123, 456],
    ids=["by_owner", "by_other_user"],
)
@pytest.mark.parametrize(
    "handler_id",
    [
        MeetingHandlerId.INVITE_USERS_CANCEL_CALLBACK,
        MeetingHandlerId.INVITE_USERS_DECLINE_CALLBACK,
    ],
    ids=["cancel", "decline"],
)
async def test_abort_invitation_when_meeting_no_longer_allows_invitations(
    handler_context: HandlerContext,
    user_with_settings: User,
    mock_session: MockDbSession,
    meeting: Meetup,
    handler_id: MeetingHandlerId,
    owner_id: int,
):
    """When the meeting can no longer be invited into, even an owner lands on the main menu.

    Both the NAME-step Cancel and the CONFIRMATION-step Decline share ``abort_invitation``,
    so both entry points must fall back to the main menu when the meeting is gone — even for the
    acting user who owns the meeting, which is what makes the ``by_owner`` case load-bearing.
    """
    if owner_id == 123:
        owner = user_with_settings
    else:
        owner = create_user(id=owner_id, tg_user_id=owner_id, first_name="Other owner")
        mock_session.add_user(user_with_settings)
    setup_db(mock_session, owner, meeting)
    deacivate_meeting(meeting)

    # Make the "even an owner" claim explicit rather than incidental: the by_owner case must
    # genuinely own the meeting, and the by_other_user case must not.
    assert (user_with_settings.own_meeting(MEETING_ID) is not None) is (owner_id == 123)

    context, _ = await call_handler(
        handler_id, handler_context=handler_context, with_meeting_id={ContextId.INVITE_USERS: MEETING_ID}
    )

    expected_view = views_factory.main_menu_view(
        RenderContext(lang=user_with_settings.lang),
        message=MeetingInviteMessages.CANCELED.rich(lang=user_with_settings.lang),
        counts=MeetingCounts(0, 0, 0),
    )
    context.api.assert_edit_message_called(handler_context.update, expected_view)


def assert_answered_with_invite_link(api: MockApi, update: Update, tapper_tg_id: int):
    """The tap opened the bot's chat on a `/start` that opens this meeting for this tapper alone."""
    answered = api.call_args("answer_callback_query").kwargs
    assert answered.keys() == {"update", "url"}
    assert answered["update"] is update
    start_prefix = bot_links.start_link("")
    assert answered["url"].startswith(start_prefix)
    payload = parse_start_payload([answered["url"].removeprefix(start_prefix)])
    assert payload is not None
    assert payload.kind == INVITE_KIND
    now = dt.datetime.now(dt.UTC)
    assert verify_invite_token(TEST_BOT_TOKEN, tapper_tg_id, payload.token, now) == MEETING_ID
    api.assert_method_just_called("answer_callback_query", times=1)


EXTERNAL_INVITE_TAP = UpdateRequest(callback_query=cb.INVITE.with_id(MEETING_ID), from_bot_chat=False)


@pytest.mark.parametrize("update", [EXTERNAL_INVITE_TAP], indirect=True)
@pytest.mark.parametrize(
    "status",
    [None, UserStatus.JOINED_ONLY],
    ids=["no_account", "account"],
)
async def test_an_invite_tap_outside_the_bot_chat_is_answered_with_the_start_link(
    handler_context: HandlerContext,
    mock_session: MockDbSession,
    meeting: Meetup,
    claim_shared_card: ClaimSharedCard,
    metrics: MetricAssertions,
    caplog: pytest.LogCaptureFixture,
    status: UserStatus | None,
):
    """Whoever holds the card gets the link and no private message is attempted: the card is what
    authorizes the tap."""
    caplog.set_level(logging.INFO)
    setup_db(mock_session, create_user(id=2, tg_user_id=456), meeting)
    claim_shared_card(meeting)
    tapper = None if status is None else create_user(id=1, tg_user_id=123, status=status)
    if tapper is not None:
        mock_session.add_user(tapper)

    context, state = await call_handler(MeetingHandlerId.INVITE_USERS_CONVERSATION, handler_context=handler_context)

    assert state is None
    assert_answered_with_invite_link(context.api, handler_context.update, 123)
    context.api.assert_method_just_called("send_message_to_user", times=0)
    metrics.assert_emitted(name=MetricKey.FAULT, value=0, times=1)
    record = log_record(caplog, INVITE_LINK_EVENT)
    assert record.__dict__["outcome"] == "link_handed_out"
    assert record.__dict__["user_id"] == (tapper.db_id if tapper is not None else None)


@pytest.mark.parametrize(
    "update",
    [UpdateRequest(callback_query=cb.INVITE.with_id(MEETING_ID), from_bot_chat=False, language_code="es")],
    indirect=True,
)
async def test_someone_without_an_account_is_told_in_their_language_that_the_meeting_is_full(
    handler_context: HandlerContext,
    mock_session: MockDbSession,
    meeting: Meetup,
    claim_shared_card: ClaimSharedCard,
    caplog: pytest.LogCaptureFixture,
):
    """The tap opens no conversation, so its block line says none was cleared."""
    caplog.set_level(logging.INFO)
    setup_db(mock_session, create_user(id=2, tg_user_id=456), meeting)
    claim_shared_card(meeting)
    fill_meeting(meeting)

    context, _ = await call_handler(MeetingHandlerId.INVITE_USERS_CONVERSATION, handler_context=handler_context)

    context.api.assert_answer_callback_query_called(
        handler_context.update, text=MeetingInviteMessages.MEETING_FULL.text(lang="es_ES"), show_alert=True
    )
    assert log_record(caplog, "Meeting invitation blocked").__dict__["conversation_state_cleared"] is False


@pytest.mark.parametrize("update", [EXTERNAL_INVITE_TAP], indirect=True)
async def test_an_invite_tap_on_a_card_that_gives_no_claim_gets_no_link(
    handler_context: HandlerContext,
    mock_session: MockDbSession,
    meeting: Meetup,
    metrics: MetricAssertions,
):
    """Signing a link is what the tap authorizes, so a card the meeting never claimed signs nothing. A
    dying account counts as none, so even its own place on the meeting gives it no claim."""
    setup_db(mock_session, create_user(id=2, tg_user_id=456), meeting)
    dying_participant = create_user(id=1, tg_user_id=123, status=UserStatus.DELETION_REQUESTED)
    mock_session.add_user(dying_participant)
    create_joined_link(user=dying_participant, meetup=meeting)

    context, _ = await call_handler(MeetingHandlerId.INVITE_USERS_CONVERSATION, handler_context=handler_context)

    context.api.assert_answer_callback_query_called(
        handler_context.update, text=MeetingDisplayMessages.DELETED_BANNER.text(lang="en"), show_alert=True
    )
    metrics.assert_emitted(name=MetricKey.UNAUTHORIZED_MEETING_CALLBACK, value=1)


async def test_a_tap_on_another_card_leaves_an_open_invite_alone(
    mock_session: MockDbSession,
    user_with_settings: User,
    conversation: ConversationTester,
    meeting: Meetup,
    claim_shared_card: ClaimSharedCard,
):
    """The tap only hands out a link, so the invite typed in the bot's chat goes on for its own meeting."""
    setup_db(mock_session, user_with_settings, meeting)
    other_meeting = create_meetup(id=MEETING_ID + 1, title="Other meeting", invitation=True)
    setup_db(mock_session, create_user(id=2, tg_user_id=456), other_meeting)
    claim_shared_card(other_meeting)
    steps = [
        ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
        ConversationStep(
            UpdateRequest(callback_query=cb.INVITE.with_id(other_meeting.db_id), from_bot_chat=False),
            expected_state=ConversationInviteState.NAME,
        ),
    ]

    result = await conversation.run(handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION, steps=steps)

    assert result.last_context.user_data is not None
    assert result.last_context.user_data.registry[ContextId.INVITE_USERS].meeting_id == MEETING_ID


async def test_a_confirmed_invite_by_someone_without_setup_ends_on_the_setup_offer(
    mock_session: MockDbSession, conversation: ConversationTester, meeting: Meetup
):
    """On the waiting list, so the recorded line is the one the guest landed on, not the default."""
    meeting.waiting_list = True
    meeting.max_members = 1
    unfinished = create_user(id=1, tg_user_id=123, status=UserStatus.JOINED_ONLY)
    setup_inviter(mock_session, unfinished, meeting, owner_id=456)

    result = await conversation.run(handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION, steps=INVITE_STEPS)

    last = result.last_context
    recorded = meeting_views.invitation_recorded_content(meeting, unfinished.lang, "Bruce Wayne", waiting_list=True)
    last.api.assert_edit_message_called(last.get_update(), views_factory.setup_offer_view(unfinished.lang, recorded))
    assert [link.user.first_name for link in meeting.joined_links if link.invited_by is unfinished] == ["Bruce Wayne"]


async def test_a_meeting_closing_while_the_name_is_typed_ends_the_invite_in_a_new_message(
    mock_session: MockDbSession, conversation: ConversationTester, meeting: Meetup
):
    """The name is a message, so there is no tap to alert and no screen of ours to replace."""
    inviter = create_user(id=1, tg_user_id=123, status=UserStatus.MEMBER)
    setup_inviter(mock_session, inviter, meeting, owner_id=456)
    steps = [
        ConversationStep.callback(
            cb.INVITE.with_id(MEETING_ID),
            expected_state=ConversationInviteState.NAME,
            after=partial(fill_meeting, meeting),
        ),
        ConversationStep.message("Bruce Wayne", expected_state=None),
    ]

    result = await conversation.run(handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION, steps=steps)

    last = result.last_context
    reason = MeetingInviteMessages.MEETING_FULL.rich(lang=inviter.lang)
    last.api.assert_send_message_to_user_called(
        inviter,
        views_factory.main_menu_view(RenderContext(lang=inviter.lang), message=reason, counts=MeetingCounts(0, 0, 0)),
    )
    last.api.assert_edit_message_not_called()
    last.api.assert_method_just_called("answer_callback_query", times=0)
    assert last.user_data is not None
    assert ContextId.INVITE_USERS not in last.user_data.registry


async def test_a_cancel_by_a_left_owner_ends_on_the_setup_offer(
    mock_session: MockDbSession, conversation: ConversationTester, meeting: Meetup
):
    """The owner's card belongs to members, so a LEFT owner gets the way into setup like anyone else."""
    inviter = create_user(id=1, tg_user_id=123, status=UserStatus.LEFT)
    setup_inviter(mock_session, inviter, meeting, owner_id=123)
    steps = [
        ConversationStep.callback(cb.INVITE.with_id(MEETING_ID), expected_state=ConversationInviteState.NAME),
        ConversationStep.callback(cb.CANCEL_INVITE_USER.with_id(MEETING_ID)),
    ]

    result = await conversation.run(handler_id=MeetingHandlerId.INVITE_USERS_CONVERSATION, steps=steps)

    last = result.last_context
    last.api.assert_edit_message_called(
        last.get_update(),
        views_factory.setup_offer_view(inviter.lang, MeetingInviteMessages.CANCELED.rich(lang=inviter.lang)),
    )
