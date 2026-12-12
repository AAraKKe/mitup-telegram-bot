"""End-to-end /start routing through ``Application.process_update``.

The re-onboarding conversation binds in REGISTRATION_HANDLERS_GROUP (-1), before the group-0
handlers. Its entry point checks ``guards.member_user``: MEMBERs return END silently so the update
falls through to the group-0 /start handler (main menu or the "inline" create-meeting deep link),
while everyone else is claimed via ``ApplicationHandlerStop`` so group 0 never runs. These tests
drive a real application with the production registry bound, so the group -1 / group 0 interaction
is exercised exactly as in production rather than handler-by-handler.
"""

import datetime as dt
import logging
from collections.abc import AsyncGenerator, Callable, Iterator
from itertools import chain, repeat
from typing import ClassVar, cast
from unittest import mock

import pytest
from pydantic import SecretStr
from sqlmodel import select
from telegram import Location, Update
from telegram.error import BadRequest, Forbidden
from telegram.ext import Application, ApplicationBuilder, ContextTypes, ConversationHandler, ExtBot

from mitup_bot import guards
from mitup_bot.acquisition import INVITE_KIND
from mitup_bot.api_wrapper import TelegramApi
from mitup_bot.custom_context import BOT_CONFIG_KEY, MitupContext, MitupUserData
from mitup_bot.handler_id import HandlerId
from mitup_bot.handlers import HandlersRegistry
from mitup_bot.handlers.meeting.enums import ConversationInviteState, ConversationMeetingState, MeetingHandlerId
from mitup_bot.handlers.meeting.invite_users import INVITE_LINK_EVENT
from mitup_bot.handlers.registration_process.enums import (
    ConversationRegistrationProcessState,
    RegistrationProcessHandlerId,
)
from mitup_bot.invite_link import INVITE_LINK_LIFETIME, mint_invite_payload
from mitup_bot.models import MeetingCounts, Meetup, User
from mitup_bot.models.users import UserStatus
from mitup_bot.patreon.pairing import PAIRING_DEEP_LINK_PREFIX
from mitup_bot.translations import TranslationEngine
from mitup_bot.utils import CommonMessages, MeetingInviteMessages, PrivacyMessages, RegistrationMessages
from mitup_bot.utils import callbacks as cb
from mitup_bot.utils.rich_message import RichContent, datetime_link_content
from mitup_bot.views import MitupView, RenderContext
from mitup_bot.views.collaborate import patreon_link_needs_setup_view
from mitup_bot.views.factory import (
    create_meeting_view,
    deleted_meeting_view,
    main_menu_view,
    request_information_with_cancel_view,
    setup_offer_view,
)
from mitup_bot.views.meeting import invitation_recorded_content
from tests.helpers import (
    MockApi,
    UpdateRequest,
    create_bot_config,
    create_meetup,
    create_member,
    create_user,
    make_test_metrics_client,
)
from tests.helpers.constants import DEFAULT_CHAT_ID, DEFAULT_TG_USER_PARAMS
from tests.helpers.fixtures import create_update
from tests.helpers.logs import log_record
from tests.helpers.stub_db import MockDbSession

# PTB keys per_chat=True/per_user=True conversation state by (chat_id, user_id); the update
# fixture defaults both ids.
CONVERSATION_KEY = (DEFAULT_CHAT_ID, DEFAULT_TG_USER_PARAMS["id"])


class RecordingContext(MitupContext):
    """Context class for process_update tests.

    ``Application.process_update`` builds one context per update via ``from_update``; injecting
    MockApi there records handler API calls instead of hitting the (mocked) bot, and keeping every
    built context lets tests assert on it afterwards.
    """

    created: ClassVar[list[MitupContext]] = []
    api_type: ClassVar[type[TelegramApi]] = MockApi

    @classmethod
    def from_update(cls, update: object, application: Application) -> MitupContext:
        assert isinstance(update, Update)
        context = MitupContext(application, update=update, metrics=make_test_metrics_client(), api=cls.api_type())
        cls.created.append(context)
        return context


def conversation_for(handler_id: HandlerId) -> ConversationHandler:
    return cast(ConversationHandler, HandlersRegistry.get_handler(handler_id))


@pytest.fixture
def get_timezone_from_api() -> Iterator[mock.MagicMock]:
    with mock.patch("mitup_bot.timezone_api.get_timezone_by_address") as timezone_patch:
        yield timezone_patch


@pytest.fixture
async def routing_app() -> AsyncGenerator[Application]:
    """A real application with the full production registry bound, initialized for process_update.

    The conversation handlers it binds are registry singletons shared with every other test; the
    autouse `clean_conversation_state` fixture is what keeps their state out of this one.
    """
    RecordingContext.created.clear()

    builder = ApplicationBuilder()
    # Same bot setup as create_test_app: a spec'd mock with no defaults so no scheduler config leaks.
    bot = mock.MagicMock(spec=ExtBot)
    bot.defaults = None
    builder.bot(bot)
    builder.context_types(ContextTypes(context=RecordingContext, user_data=MitupUserData))
    app = builder.build()
    # Mirror create_test_app / MitupRuntime: stash a BotConfig so `context.bot_config`
    # (used by guards.is_admin) resolves. Empty allowlist keeps the acting user a non-admin.
    app.bot_data[BOT_CONFIG_KEY] = create_bot_config([])

    HandlersRegistry.bind(app)
    await app.initialize()
    try:
        yield app
    finally:
        await app.shutdown()


async def process_update(app: Application, update: Update) -> MockApi:
    """Feed the update through the full handler-group chain and return the recording api."""
    # CommandHandler.check_update resolves the command's @mention through message.get_bot(),
    # so the update must be bound to the application's bot (as PTB does when de-serializing).
    if update.effective_message is not None:
        update.effective_message.set_bot(app.bot)
    await app.process_update(update)
    assert RecordingContext.created, "No handler matched the update"
    return cast(MockApi, RecordingContext.created[-1].api)


def register_member_lookup(mock_session: MockDbSession, user: User):
    member_lookup = select(User).where(
        User.tg_user_id == user.tg_user_id,
        User.status == UserStatus.MEMBER,
    )
    mock_session.add_objects_with_statement(member_lookup, (user,))


def register_member(mock_session: MockDbSession, user: User):
    """Seed both lookups a MEMBER /start triggers: guards.member_user and User.by_tg_user_id."""
    mock_session.add_user(user)
    register_member_lookup(mock_session, user)


def store_created_user(mock_session: MockDbSession) -> User:
    """Make the row /start created visible to later updates, as the database would.

    guards.member_user filters on status, so its lookup finds the row only when it is a MEMBER.
    """
    created_user = next(obj for obj in mock_session.objects_added if isinstance(obj, User))
    mock_session.add_user(created_user)
    if created_user.status is UserStatus.MEMBER:
        register_member_lookup(mock_session, created_user)
    return created_user


def assert_still_onboarding(api: MockApi, update: Update, user: User):
    """The prompt must be the only message sent, which rules out the main menu."""
    api.assert_send_message_called(
        update,
        RegistrationMessages.TIMEZONE_PROMPT.rich(first_name=user.first_name, lang=user.lang),
    )
    registration = conversation_for(RegistrationProcessHandlerId.TIMEZONE_CONVERSATION)
    assert registration._conversations.get(CONVERSATION_KEY) == ConversationRegistrationProcessState.TIMEZONE
    assert user.status is UserStatus.ONBOARDING
    assert user.member_time is None


@pytest.mark.parametrize(
    "update",
    [UpdateRequest(command="start"), UpdateRequest(command="start", command_args="inlinemenu")],
    indirect=True,
    ids=["bare_start", "refused_share_link"],
)
async def test_member_start_falls_through_to_main_menu(
    routing_app: Application,
    update: Update,
    user_with_settings: User,
    mock_session: MockDbSession,
):
    """A MEMBER's /start is released by the group -1 entry (silent END) and reaches group 0."""
    user_with_settings.status = UserStatus.MEMBER
    register_member(mock_session, user_with_settings)

    api = await process_update(routing_app, update)

    # times=1 asserts the main menu was the ONLY message: the re-onboarding prompt never fired.
    api.assert_send_message_called(
        update, main_menu_view(RenderContext(lang=user_with_settings.lang), counts=MeetingCounts(0, 0, 0))
    )
    registration = conversation_for(RegistrationProcessHandlerId.TIMEZONE_CONVERSATION)
    assert registration._conversations.get(CONVERSATION_KEY) is None


@pytest.mark.parametrize(
    "status",
    [UserStatus.ONBOARDING, UserStatus.JOINED_ONLY, UserStatus.LEFT],
    ids=["onboarding", "joined_only", "left"],
)
@pytest.mark.parametrize("update", [UpdateRequest(command="start")], indirect=True)
async def test_non_member_start_is_claimed_by_reonboarding(
    routing_app: Application,
    update: Update,
    mock_session: MockDbSession,
    status: UserStatus,
):
    """A non-member's /start is claimed in group -1: the timezone prompt is sent,
    the conversation enters TIMEZONE, and the group-0 /start handler never runs."""
    existing_user = create_user(id=1, tg_user_id=123, status=status)
    mock_session.add_object(existing_user, "tg_user_id")

    api = await process_update(routing_app, update)

    # times=1: the prompt was the only message — no main menu means group 0 was stopped.
    api.assert_send_message_called(
        update,
        RegistrationMessages.TIMEZONE_PROMPT.rich(first_name=existing_user.first_name),
    )
    registration = conversation_for(RegistrationProcessHandlerId.TIMEZONE_CONVERSATION)
    assert registration._conversations.get(CONVERSATION_KEY) == ConversationRegistrationProcessState.TIMEZONE
    # The existing row is reused; no new User row is created for re-onboarding.
    mock_session.assert_not_added()


@pytest.mark.parametrize("update", [UpdateRequest(command="start")], indirect=True)
async def test_pending_deletion_start_is_rejected_without_reonboarding(
    routing_app: Application,
    update: Update,
    mock_session: MockDbSession,
):
    """A /start during the deletion window gets the pending-deletion notice: the row is not reused
    or promoted (no undo), no conversation starts, and the group-0 /start handler never runs."""
    marked_user = create_user(id=1, tg_user_id=123, status=UserStatus.DELETION_REQUESTED)
    mock_session.add_object(marked_user, "tg_user_id")

    api = await process_update(routing_app, update)

    # times=1: the notice was the only message — no timezone prompt and no main menu.
    api.assert_send_message_called(update, PrivacyMessages.PENDING_DELETION_ALERT.rich(lang=marked_user.lang))
    registration = conversation_for(RegistrationProcessHandlerId.TIMEZONE_CONVERSATION)
    assert registration._conversations.get(CONVERSATION_KEY) is None
    assert marked_user.status is UserStatus.DELETION_REQUESTED
    mock_session.assert_not_added()


@pytest.mark.parametrize("update", [UpdateRequest(command="start")], indirect=True)
async def test_brand_new_user_start_is_claimed_by_reonboarding(
    routing_app: Application,
    update: Update,
    mock_session: MockDbSession,
):
    """A /start from a user with no row at all is claimed in group -1 with a freshly created row."""
    api = await process_update(routing_app, update)

    api.assert_send_message_called(
        update,
        RegistrationMessages.TIMEZONE_PROMPT.rich(first_name=DEFAULT_TG_USER_PARAMS["first_name"]),
    )
    registration = conversation_for(RegistrationProcessHandlerId.TIMEZONE_CONVERSATION)
    assert registration._conversations.get(CONVERSATION_KEY) == ConversationRegistrationProcessState.TIMEZONE

    added_users = [obj for obj in mock_session.objects_added if isinstance(obj, User)]
    assert len(added_users) == 1
    assert added_users[0].tg_user_id == DEFAULT_TG_USER_PARAMS["id"]


@pytest.mark.parametrize("update", [UpdateRequest(command="start", command_args="inline")], indirect=True)
async def test_member_start_inline_deep_link_enters_create_meeting(
    routing_app: Application,
    update: Update,
    user_with_settings: User,
    mock_session: MockDbSession,
):
    """A MEMBER's "/start inline" deep link falls through group -1 and enters the group-0
    create-meeting conversation at TITLE."""
    user_with_settings.status = UserStatus.MEMBER
    register_member(mock_session, user_with_settings)

    api = await process_update(routing_app, update)

    api.assert_send_message_called(
        update, create_meeting_view(RenderContext(lang=user_with_settings.lang), datetime_link=datetime_link_content())
    )
    create_meeting = conversation_for(MeetingHandlerId.CREATE_MEETING_CONVERSATION)
    assert create_meeting._conversations.get(CONVERSATION_KEY) == ConversationMeetingState.TITLE
    registration = conversation_for(RegistrationProcessHandlerId.TIMEZONE_CONVERSATION)
    assert registration._conversations.get(CONVERSATION_KEY) is None


@pytest.mark.parametrize("update", [UpdateRequest(command="start")], indirect=True)
async def test_second_start_from_a_brand_new_user_stays_on_the_timezone_prompt(
    routing_app: Application,
    update: Update,
    mock_session: MockDbSession,
):
    await process_update(routing_app, update)
    created_user = store_created_user(mock_session)

    api = await process_update(routing_app, update)

    assert_still_onboarding(api, update, created_user)


@pytest.mark.parametrize(
    ("update", "second_payload", "acquisition_source"),
    [
        (UpdateRequest(command="start", command_args="src_web"), "src_blog", "src_web"),
        (UpdateRequest(command="start", command_args="inline"), "inline", "inline"),
        (UpdateRequest(command="start", command_args="src_web"), "inline", "src_web"),
    ],
    indirect=["update"],
    ids=["acquisition_twice", "inline_twice", "acquisition_then_inline"],
)
async def test_second_deep_link_tap_stays_on_the_timezone_prompt_and_keeps_the_first_source(
    routing_app: Application,
    update: Update,
    mock_session: MockDbSession,
    second_payload: str,
    acquisition_source: str,
):
    await process_update(routing_app, update)
    created_user = store_created_user(mock_session)
    second_tap = create_update(UpdateRequest(command="start", command_args=second_payload))

    api = await process_update(routing_app, second_tap)

    assert_still_onboarding(api, second_tap, created_user)
    create_meeting = conversation_for(MeetingHandlerId.CREATE_MEETING_CONVERSATION)
    assert create_meeting._conversations.get(CONVERSATION_KEY) is None
    assert created_user.acquisition_source == acquisition_source


@pytest.mark.parametrize("update", [UpdateRequest(command="start")], indirect=True)
async def test_start_after_a_restart_lost_the_conversation_prompts_an_unfinished_user_again(
    routing_app: Application,
    update: Update,
    mock_session: MockDbSession,
):
    await process_update(routing_app, update)
    created_user = store_created_user(mock_session)
    conversation_for(RegistrationProcessHandlerId.TIMEZONE_CONVERSATION)._conversations.clear()

    api = await process_update(routing_app, update)

    assert_still_onboarding(api, update, created_user)


@pytest.mark.parametrize("update", [UpdateRequest(command="start")], indirect=True)
async def test_pairing_link_during_onboarding_asks_for_setup_and_keeps_the_timezone_prompt_open(
    routing_app: Application,
    update: Update,
    mock_session: MockDbSession,
):
    await process_update(routing_app, update)
    created_user = store_created_user(mock_session)
    pairing_tap = create_update(UpdateRequest(command="start", command_args=f"{PAIRING_DEEP_LINK_PREFIX}_code"))

    api = await process_update(routing_app, pairing_tap)

    api.assert_send_message_called(pairing_tap, patreon_link_needs_setup_view(created_user.lang))
    registration = conversation_for(RegistrationProcessHandlerId.TIMEZONE_CONVERSATION)
    assert registration._conversations.get(CONVERSATION_KEY) == ConversationRegistrationProcessState.TIMEZONE


@pytest.mark.parametrize("update", [UpdateRequest(command="start")], indirect=True)
async def test_answer_after_the_row_was_purged_asks_for_start_and_start_sets_the_user_up_again(
    routing_app: Application,
    update: Update,
    mock_session: MockDbSession,
):
    """The created row is never stored, which is what a lookup sees once the sweep has deleted it."""
    await process_update(routing_app, update)
    answer = create_update(UpdateRequest(message_text="Madrid"))

    answer_api = await process_update(routing_app, answer)

    notice = CommonMessages.ACCOUNT_NOT_FOUND.rich(lang=TranslationEngine.FALLBACK_LANG)
    answer_api.assert_send_message_called(answer, notice)

    start_api = await process_update(routing_app, update)

    start_api.assert_send_message_called(
        update,
        RegistrationMessages.TIMEZONE_PROMPT.rich(first_name=DEFAULT_TG_USER_PARAMS["first_name"]),
    )
    registration = conversation_for(RegistrationProcessHandlerId.TIMEZONE_CONVERSATION)
    assert registration._conversations.get(CONVERSATION_KEY) == ConversationRegistrationProcessState.TIMEZONE


@pytest.mark.parametrize("update", [UpdateRequest(command="start")], indirect=True)
async def test_main_menu_appears_only_after_the_timezone_is_answered(
    routing_app: Application,
    update: Update,
    mock_session: MockDbSession,
    get_timezone_from_api: mock.MagicMock,
):
    await process_update(routing_app, update)
    created_user = store_created_user(mock_session)
    second_start_api = await process_update(routing_app, update)
    assert_still_onboarding(second_start_api, update, created_user)
    get_timezone_from_api.return_value = "Europe/Madrid"
    answer = create_update(UpdateRequest(message_text="Madrid"))

    answer_api = await process_update(routing_app, answer)

    registration = conversation_for(RegistrationProcessHandlerId.TIMEZONE_CONVERSATION)
    assert registration._conversations.get(CONVERSATION_KEY) is None
    assert created_user.status is UserStatus.MEMBER
    assert created_user.member_time is not None
    lang = created_user.lang
    user_guide = RichContent.link(
        RegistrationMessages.USER_GUIDE_LABEL.text(lang=lang), "https://mitup.social/user-guide/"
    )
    welcome = RegistrationMessages.REGISTRATION_COMPLETE.rich(
        timezone="Europe/Madrid", user_guide=user_guide, lang=lang
    )
    answer_api.assert_send_message_called(
        answer, main_menu_view(RenderContext(lang=lang), message=welcome, counts=MeetingCounts(0, 0, 0))
    )

    register_member_lookup(mock_session, created_user)
    final_start_api = await process_update(routing_app, update)

    final_start_api.assert_send_message_called(
        update, main_menu_view(RenderContext(lang=lang), counts=MeetingCounts(0, 0, 0))
    )
    assert registration._conversations.get(CONVERSATION_KEY) is None


# --- A handler that fails ahead of the default group ---


class FirstSendFailsApi(MockApi):
    def __init__(self):
        super().__init__()
        self.register_on_method("send_message", side_effect=chain([ConnectionError()], repeat(mock.DEFAULT)))


def setup_error_view(lang: str) -> MitupView:
    return setup_offer_view(lang, CommonMessages.UNEXPECTED_ERROR_ALERT.rich(lang=lang))


@pytest.fixture
def newcomer(mock_session: MockDbSession) -> User:
    user = create_user(id=1, tg_user_id=DEFAULT_TG_USER_PARAMS["id"], status=UserStatus.ONBOARDING)
    mock_session.add_user(user)
    return user


@pytest.mark.parametrize(
    ("update", "refused_screen", "taps_answered"),
    [
        (
            UpdateRequest(callback_query=cb.START_SETUP),
            lambda user: RegistrationMessages.TIMEZONE_PROMPT.rich(first_name=user.first_name, lang=user.lang),
            1,
        ),
        (
            UpdateRequest(command="start", command_args=f"{PAIRING_DEEP_LINK_PREFIX}_code"),
            lambda user: patreon_link_needs_setup_view(user.lang),
            0,
        ),
    ],
    indirect=["update"],
    ids=["start_setup", "patreon_link"],
)
async def test_a_screen_that_cannot_be_sent_is_answered_once_with_the_error(
    routing_app: Application,
    update: Update,
    newcomer: User,
    monkeypatch: pytest.MonkeyPatch,
    refused_screen: Callable[[User], MitupView | RichContent],
    taps_answered: int,
):
    monkeypatch.setattr(RecordingContext, "api_type", FirstSendFailsApi)

    api = await process_update(routing_app, update)

    sent = [call.kwargs["view"] for call in api.call_args_list("send_message")]
    assert sent == [refused_screen(newcomer), setup_error_view(newcomer.lang)]
    api.assert_edit_message_not_called()
    assert len(api.call_args_list("answer_callback_query")) == taps_answered
    assert conversation_for(RegistrationProcessHandlerId.TIMEZONE_CONVERSATION)._conversations == {}


@pytest.mark.parametrize(
    ("lookup", "answer"),
    [
        ("get_timezone_by_address", UpdateRequest(message_text="Madrid")),
        ("get_timezone_by_location", UpdateRequest(location=Location(longitude=-3.7, latitude=40.4))),
    ],
    ids=["text", "location"],
)
async def test_a_failed_timezone_answer_is_not_taken_by_a_meeting_being_created(
    routing_app: Application, mock_session: MockDbSession, newcomer: User, lookup: str, answer: UpdateRequest
):
    await process_update(routing_app, create_update(UpdateRequest(command="start")))
    await process_update(routing_app, create_update(UpdateRequest(callback_query=cb.CREATE_MEETING)))
    create_meeting = conversation_for(MeetingHandlerId.CREATE_MEETING_CONVERSATION)
    assert create_meeting._conversations.get(CONVERSATION_KEY) == ConversationMeetingState.TITLE
    update = create_update(answer)

    with mock.patch(f"mitup_bot.timezone_api.{lookup}", side_effect=ConnectionError):
        api = await process_update(routing_app, update)

    api.assert_send_message_called(update, setup_error_view(newcomer.lang))
    assert conversation_for(RegistrationProcessHandlerId.TIMEZONE_CONVERSATION)._conversations == {}
    assert create_meeting._conversations == {}
    assert not [added for added in mock_session.objects_added if isinstance(added, Meetup)]


# --- The invite deep link ---

INVITE_MEETING_ID = 999
# The invite conversation is registered per_chat=False, so PTB keys it by user alone.
INVITE_CONVERSATION_KEY = (DEFAULT_TG_USER_PARAMS["id"],)
# The token `create_bot_config` stashes, from which the link signing key is derived.
TEST_BOT_TOKEN = SecretStr("test-token")


@pytest.fixture
def invite_meeting(mock_session: MockDbSession) -> Meetup:
    owner = create_member(id=2, tg_user_id=456)
    meeting = create_meetup(id=INVITE_MEETING_ID, title="Board games", invitation=True)
    owner.meetups.append(meeting)
    mock_session.add_object(meeting, "id")
    return meeting


def invite_link_start(
    tg_user_id: int = DEFAULT_TG_USER_PARAMS["id"], minted_at: dt.datetime | None = None, payload: str | None = None
) -> Update:
    """The `/start` an Invite tap's deep link sends, minted for *tg_user_id* unless *payload* is given."""
    minted = mint_invite_payload(TEST_BOT_TOKEN, tg_user_id, INVITE_MEETING_ID, minted_at or dt.datetime.now(dt.UTC))
    return create_update(UpdateRequest(command="start", command_args=payload or minted))


def name_prompt(lang: str) -> MitupView:
    return request_information_with_cancel_view(
        RenderContext(lang=lang),
        message=MeetingInviteMessages.PROMPT.rich(lang=lang),
        callback_data=cb.CANCEL_INVITE_USER.with_id(INVITE_MEETING_ID),
    )


def invite_state() -> object:
    return conversation_for(MeetingHandlerId.INVITE_USERS_CONVERSATION)._conversations.get(INVITE_CONVERSATION_KEY)


def onboarding_state() -> object:
    return conversation_for(RegistrationProcessHandlerId.TIMEZONE_CONVERSATION)._conversations.get(CONVERSATION_KEY)


async def invite_bruce(app: Application) -> MockApi:
    """Answer the name prompt and confirm, returning the api of the confirmation."""
    await process_update(app, create_update(UpdateRequest(message_text="Bruce Wayne")))
    assert invite_state() is ConversationInviteState.CONFIRMATION
    return await process_update(
        app, create_update(UpdateRequest(callback_query=cb.CONFIRM_INVITE_USER.with_id(INVITE_MEETING_ID)))
    )


async def test_a_newcomer_invites_first_then_enters_setup_from_the_offer(
    routing_app: Application, mock_session: MockDbSession, invite_meeting: Meetup, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.INFO)
    start_api = await process_update(routing_app, invite_link_start())

    followed = log_record(caplog, INVITE_LINK_EVENT)
    assert (followed.__dict__["outcome"], followed.__dict__["status"]) == ("name_prompted", "onboarding")

    newcomer = store_created_user(mock_session)
    assert newcomer.status is UserStatus.ONBOARDING
    assert newcomer.acquisition_source == INVITE_KIND
    start_api.assert_send_message_to_user_called(newcomer, name_prompt(newcomer.lang))
    assert invite_state() is ConversationInviteState.NAME
    assert onboarding_state() is None

    confirm_api = await invite_bruce(routing_app)

    assert [link.user.first_name for link in invite_meeting.joined_links] == ["Bruce Wayne"]
    confirm = RecordingContext.created[-1].get_update()
    confirm_api.assert_edit_message_called(
        confirm,
        setup_offer_view(
            newcomer.lang, invitation_recorded_content(invite_meeting, newcomer.lang, "Bruce Wayne", waiting_list=False)
        ),
    )
    confirm_api.assert_send_message_not_called()
    assert invite_state() is None
    assert onboarding_state() is None
    assert newcomer.status is UserStatus.ONBOARDING

    setup_tap = create_update(UpdateRequest(callback_query=cb.START_SETUP))
    setup_api = await process_update(routing_app, setup_tap)

    assert setup_api.call_args("answer_callback_query").kwargs == {"update": setup_tap}
    setup_api.assert_send_message_called(
        setup_tap, RegistrationMessages.TIMEZONE_PROMPT.rich(first_name=newcomer.first_name, lang=newcomer.lang)
    )
    assert onboarding_state() is ConversationRegistrationProcessState.TIMEZONE
    assert newcomer.status is UserStatus.ONBOARDING


async def test_starting_setup_after_blocking_the_bot_says_why_nothing_arrives(
    routing_app: Application, mock_session: MockDbSession, monkeypatch: pytest.MonkeyPatch
):
    """The tap stays open until the prompt is sent, so the one answer Telegram takes carries the reason."""
    monkeypatch.setattr(RecordingContext, "api_type", TelegramApi)
    bot = cast(mock.MagicMock, routing_app.bot)
    bot.do_api_request.side_effect = Forbidden("bot was blocked by the user")
    tap = create_update(UpdateRequest(callback_query=cb.START_SETUP))

    await process_update(routing_app, tap)

    bot.answer_callback_query.assert_awaited_once_with(
        guards.callback_query(tap).id,
        text=CommonMessages.BOT_BLOCKED_ALERT.text(lang=TranslationEngine.FALLBACK_LANG),
        show_alert=True,
        url=None,
    )


async def test_a_setup_tap_that_cannot_be_answered_still_enters_setup(
    routing_app: Application, mock_session: MockDbSession, monkeypatch: pytest.MonkeyPatch
):
    """The timezone question is already in the chat, so the reply to it has to be understood."""
    monkeypatch.setattr(MockApi, "answer_callback_query", mock.AsyncMock(side_effect=BadRequest("Query is too old")))

    await process_update(routing_app, create_update(UpdateRequest(callback_query=cb.START_SETUP)))

    assert onboarding_state() is ConversationRegistrationProcessState.TIMEZONE


async def test_an_existing_row_without_setup_is_reused_with_its_status(
    routing_app: Application, mock_session: MockDbSession, invite_meeting: Meetup
):
    joined_only = create_user(id=1, tg_user_id=DEFAULT_TG_USER_PARAMS["id"], status=UserStatus.JOINED_ONLY)
    mock_session.add_user(joined_only)

    start_api = await process_update(routing_app, invite_link_start())

    start_api.assert_send_message_to_user_called(joined_only, name_prompt(joined_only.lang))
    mock_session.assert_not_added()
    assert joined_only.status is UserStatus.JOINED_ONLY


async def test_an_invite_link_ends_onboarding_in_progress_and_takes_the_name_as_the_guest(
    routing_app: Application,
    mock_session: MockDbSession,
    invite_meeting: Meetup,
    get_timezone_from_api: mock.MagicMock,
    caplog: pytest.LogCaptureFixture,
):
    caplog.set_level(logging.INFO)
    await process_update(routing_app, create_update(UpdateRequest(command="start")))
    newcomer = store_created_user(mock_session)
    assert onboarding_state() is ConversationRegistrationProcessState.TIMEZONE

    start_api = await process_update(routing_app, invite_link_start())

    start_api.assert_send_message_to_user_called(newcomer, name_prompt(newcomer.lang))
    assert onboarding_state() is None
    assert invite_state() is ConversationInviteState.NAME
    assert log_record(caplog, "Onboarding entry declined").__dict__["reason"] == "invite_link_first"

    await process_update(routing_app, create_update(UpdateRequest(message_text="Bruce Wayne")))

    assert invite_state() is ConversationInviteState.CONFIRMATION
    get_timezone_from_api.assert_not_called()


@pytest.mark.parametrize(
    ("member", "minted_for_another_user", "reason", "level"),
    [(True, True, "signature_mismatch", logging.WARNING), (False, False, "expired", logging.INFO)],
    ids=["member_foreign_link", "not_onboarded_expired_link"],
)
async def test_a_link_that_opens_nothing_ends_on_one_screen_saying_so(
    routing_app: Application,
    mock_session: MockDbSession,
    user_with_settings: User,
    invite_meeting: Meetup,
    caplog: pytest.LogCaptureFixture,
    member: bool,
    minted_for_another_user: bool,
    reason: str,
    level: int,
):
    """An expired link is the ordinary end of one; a link never valid for this user is worth a warning."""
    caplog.set_level(logging.INFO)
    user_with_settings.status = UserStatus.MEMBER if member else UserStatus.JOINED_ONLY
    if member:
        register_member(mock_session, user_with_settings)
    else:
        mock_session.add_user(user_with_settings)
    if minted_for_another_user:
        start = invite_link_start(tg_user_id=DEFAULT_TG_USER_PARAMS["id"] + 1)
    else:
        start = invite_link_start(minted_at=dt.datetime.now(dt.UTC) - INVITE_LINK_LIFETIME - dt.timedelta(minutes=1))

    api = await process_update(routing_app, start)

    lang = user_with_settings.lang
    refusal = MeetingInviteMessages.LINK_NOT_VALID.rich(lang=lang)
    expected = (
        main_menu_view(RenderContext(lang=lang), message=refusal, counts=MeetingCounts(0, 0, 0))
        if member
        else setup_offer_view(lang, refusal)
    )
    api.assert_send_message_to_user_called(user_with_settings, expected)
    assert invite_state() is None
    assert onboarding_state() is None
    assert invite_meeting.joined_links == []
    record = log_record(caplog, INVITE_LINK_EVENT)
    assert (record.levelno, record.__dict__["outcome"], record.__dict__["reason"]) == (level, "refused", reason)
    # A member never enters the onboarding funnel, so no line of it names them.
    assert ("Onboarding user resolved" in caplog.messages) is not member


async def test_a_link_to_a_meeting_that_stopped_taking_guests_is_refused_politely(
    routing_app: Application, mock_session: MockDbSession, user_with_settings: User, invite_meeting: Meetup
):
    user_with_settings.status = UserStatus.MEMBER
    register_member(mock_session, user_with_settings)
    invite_meeting.allow_invitation = False

    api = await process_update(routing_app, invite_link_start())

    lang = user_with_settings.lang
    api.assert_send_message_to_user_called(
        user_with_settings,
        main_menu_view(
            RenderContext(lang=lang),
            message=MeetingInviteMessages.INVITES_DISABLED.rich(lang=lang),
            counts=MeetingCounts(0, 0, 0),
        ),
    )
    assert invite_state() is None


async def test_a_link_to_a_meeting_that_is_gone_shows_the_deleted_meeting_screen(
    routing_app: Application, mock_session: MockDbSession, user_with_settings: User
):
    user_with_settings.status = UserStatus.MEMBER
    register_member(mock_session, user_with_settings)
    start = invite_link_start()

    api = await process_update(routing_app, start)

    lang = user_with_settings.lang
    api.assert_send_message_called(
        start,
        deleted_meeting_view(RenderContext(lang=lang)).with_footnote(
            MeetingInviteMessages.FLOW_CONTEXT.rich(lang=lang)
        ),
    )
    assert invite_state() is None


async def test_a_member_tapping_an_old_start_setup_button_gets_the_main_menu(
    routing_app: Application, mock_session: MockDbSession, user_with_settings: User, invite_meeting: Meetup
):
    """The tap is claimed whole: it is answered once, and an invite in progress keeps going."""
    user_with_settings.status = UserStatus.MEMBER
    register_member(mock_session, user_with_settings)
    await process_update(routing_app, invite_link_start())
    assert invite_state() is ConversationInviteState.NAME
    tap = create_update(UpdateRequest(callback_query=cb.START_SETUP))

    api = await process_update(routing_app, tap)

    assert api.call_args_list("answer_callback_query") == [mock.call(update=tap)]
    api.assert_edit_message_called(
        tap, main_menu_view(RenderContext(lang=user_with_settings.lang), counts=MeetingCounts(0, 0, 0))
    )
    assert onboarding_state() is None
    assert invite_state() is ConversationInviteState.NAME


@pytest.fixture
def member(mock_session: MockDbSession, user_with_settings: User) -> User:
    user_with_settings.status = UserStatus.MEMBER
    register_member(mock_session, user_with_settings)
    return user_with_settings


def foreign_link_start() -> Update:
    """The `/start` of a link signed for somebody else, which opens nothing for this person."""
    return invite_link_start(tg_user_id=DEFAULT_TG_USER_PARAMS["id"] + 1)


def link_refusal(lang: str) -> MitupView:
    return main_menu_view(
        RenderContext(lang=lang),
        message=MeetingInviteMessages.LINK_NOT_VALID.rich(lang=lang),
        counts=MeetingCounts(0, 0, 0),
    )


async def test_a_refused_link_leaves_the_meeting_being_created_open(
    routing_app: Application, mock_session: MockDbSession, member: User
):
    """The create-meeting flow answers any command itself, so the refusal has to come before it."""
    await process_update(routing_app, create_update(UpdateRequest(callback_query=cb.CREATE_MEETING)))

    api = await process_update(routing_app, foreign_link_start())

    api.assert_send_message_to_user_called(member, link_refusal(member.lang))
    api.assert_send_message_not_called()

    await process_update(routing_app, create_update(UpdateRequest(message_text="Board games night")))

    assert [obj.title for obj in mock_session.objects_added if isinstance(obj, Meetup)] == ["Board games night"]


async def test_a_refused_link_leaves_the_open_invite_as_it_was(
    routing_app: Application, member: User, invite_meeting: Meetup
):
    await process_update(routing_app, invite_link_start())

    api = await process_update(routing_app, foreign_link_start())
    api.assert_send_message_to_user_called(member, link_refusal(member.lang))

    await invite_bruce(routing_app)
    assert [link.user.first_name for link in invite_meeting.joined_links] == ["Bruce Wayne"]


async def test_a_refused_link_leaves_onboarding_open(routing_app: Application, mock_session: MockDbSession):
    await process_update(routing_app, create_update(UpdateRequest(command="start")))
    newcomer = store_created_user(mock_session)

    api = await process_update(routing_app, foreign_link_start())

    refusal = MeetingInviteMessages.LINK_NOT_VALID.rich(lang=newcomer.lang)
    api.assert_send_message_to_user_called(newcomer, setup_offer_view(newcomer.lang, refusal))
    assert onboarding_state() is ConversationRegistrationProcessState.TIMEZONE


async def test_a_refused_link_tells_someone_being_deleted_so_once(
    routing_app: Application, mock_session: MockDbSession
):
    leaving = create_user(id=1, tg_user_id=DEFAULT_TG_USER_PARAMS["id"], status=UserStatus.DELETION_REQUESTED)
    mock_session.add_user(leaving)

    api = await process_update(routing_app, foreign_link_start())

    api.assert_send_message_to_user_called(leaving, PrivacyMessages.PENDING_DELETION_ALERT.rich(lang=leaving.lang))
    api.assert_send_message_not_called()


async def test_a_refused_link_whose_answer_fails_ends_the_open_flow_with_the_error(
    routing_app: Application,
    mock_session: MockDbSession,
    member: User,
    monkeypatch: pytest.MonkeyPatch,
):
    await process_update(routing_app, create_update(UpdateRequest(callback_query=cb.CREATE_MEETING)))
    start = foreign_link_start()
    with monkeypatch.context() as first_send_fails:
        first_send_fails.setattr(MockApi, "send_message_to_user", mock.AsyncMock(side_effect=ConnectionError))
        api = await process_update(routing_app, start)

    error_notice = CommonMessages.UNEXPECTED_ERROR.rich(lang=member.lang)
    api.assert_send_message_called(start, main_menu_view(RenderContext(lang=member.lang), message=error_notice))

    await process_update(routing_app, create_update(UpdateRequest(message_text="Board games night")))
    assert not [added for added in mock_session.objects_added if isinstance(added, Meetup)]


async def test_canceling_an_invite_twice_keeps_the_way_into_setup(
    routing_app: Application, mock_session: MockDbSession, invite_meeting: Meetup
):
    await process_update(routing_app, invite_link_start())
    newcomer = store_created_user(mock_session)
    cancel = create_update(UpdateRequest(callback_query=cb.CANCEL_INVITE_USER.with_id(INVITE_MEETING_ID)))

    first = await process_update(routing_app, cancel)
    second = await process_update(routing_app, cancel)

    canceled = MeetingInviteMessages.CANCELED.rich(lang=newcomer.lang)
    first.assert_edit_message_called(cancel, setup_offer_view(newcomer.lang, canceled))
    second.assert_edit_message_not_called()
    assert second.call_args_list("answer_callback_query") == [mock.call(update=cancel)]
