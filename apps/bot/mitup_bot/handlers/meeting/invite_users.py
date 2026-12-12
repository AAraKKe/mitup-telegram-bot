import datetime as dt
import functools
import logging
from collections.abc import Callable

import structlog
from sqlmodel.ext.asyncio.session import AsyncSession
from telegram import CallbackQuery, Update
from telegram.ext import ApplicationHandlerStop, ConversationHandler, filters

from mitup_bot import bot_links, guards, invite_link, limits, views
from mitup_bot.acquisition import INVITE_KIND
from mitup_bot.callback_data import CallbackData
from mitup_bot.custom_context import ContextId
from mitup_bot.db import racy_flush, with_session
from mitup_bot.exceptions import UserPendingDeletion
from mitup_bot.handlers import HandlersRegistry
from mitup_bot.handlers.personal_filters import RichMessageFilter, StartPayloadFilter
from mitup_bot.handlers.registration_process.utils import get_or_create_onboarding_user
from mitup_bot.handlers.stale_conversation import answer_stale_conversation_button
from mitup_bot.handlers.start_payload import parse_start_payload
from mitup_bot.handlers.utils import message_kind
from mitup_bot.mitup_types import HandlerCallback, TMitupContext
from mitup_bot.models import Meetup, User
from mitup_bot.models.joined_users import JOINED_USERS_UNIQUE_CONSTRAINT
from mitup_bot.models.users import UserStatus
from mitup_bot.monitoring.metric_keys import Feature, MetricKey
from mitup_bot.translations import locale_for_language_code
from mitup_bot.utils import CommonMessages, MeetingInviteMessages, MeetingJoinMessages, PrivacyMessages
from mitup_bot.utils import callbacks as cb
from mitup_bot.utils.messages import MessageBase
from mitup_bot.utils.rich_message import RichContent
from mitup_bot.views import MitupView
from mitup_bot.views import meeting as meeting_views
from mitup_bot.views.factory import confirmation_view, landing_view, setup_offer_view
from mitup_bot.views.meeting_text import title_content

from .enums import INVITE_LINK_CHECK_GROUP, ConversationInviteState, MeetingHandlerId

log = structlog.get_logger(__name__)


INVITE_LINK_EVENT = "Invite link handled"
INVITE_NAME_REJECTED_EVENT = "Invite name rejected"


def invitations_open(meeting: Meetup) -> bool:
    """Whether `meeting` still takes guests: it has a free spot and its owner still accepts additions."""
    return meeting.join_allowed() and meeting.allow_invitation


def invitations_closed_message(
    meeting: Meetup, step: str, user_db_id: int | None, *, conversation_state_cleared: bool = True
) -> MeetingInviteMessages | None:
    """Explain why `meeting` takes no guests, logging the block, or None while it still takes them.

    The two business rules are the flow's own, not a matter of access: whoever got this far may act on
    the meeting, and what stops them is the meeting being full or its guest list being closed. The
    same block can happen at several points in the flow, so `step` says which one this was.
    """
    if invitations_open(meeting):
        return None

    invitations_disabled = meeting.join_allowed()
    log.info(
        "Meeting invitation blocked",
        user_id=user_db_id,
        reason="invitations_disabled" if invitations_disabled else "meeting_full",
        step=step,
        conversation_state_cleared=conversation_state_cleared,
    )
    return MeetingInviteMessages.INVITES_DISABLED if invitations_disabled else MeetingInviteMessages.MEETING_FULL


def only_when(
    acts: Callable[[TMitupContext, CallbackQuery], bool],
) -> Callable[[HandlerCallback], HandlerCallback]:
    """Run the handler only for a tap `acts` accepts; any other gets the stale-button answer and leaves
    the open invite as it is.

    Must wrap OUTSIDE `with_session`: the stale-button answer opens a session of its own.
    """

    def wrapper(handler: HandlerCallback) -> HandlerCallback:
        @functools.wraps(handler)
        async def guarded(update: Update, context: TMitupContext) -> object | None:
            query = guards.callback_query(update)
            if not acts(context, query):
                await answer_stale_conversation_button(context, update)
                return None
            # A handler that raises ends the flow too, on the screen its error is answered with.
            try:
                return await handler(update, context)
            finally:
                context.store_flow_ending_tap(query)

        return guarded

    return wrapper


def on_the_latest_screen(context: TMitupContext, query: CallbackQuery) -> bool:
    """Confirming adds the last name sent, so only the screen showing that name may do it."""
    return context.on_current_screen(ContextId.INVITE_USERS, query)


def for_the_open_meeting(context: TMitupContext, query: CallbackQuery) -> bool:
    """Canceling means the same on every screen of the open invite, however many it has sent."""
    with context.meeting_id(ContextId.INVITE_USERS, ensure_clean=False) as meeting_id:
        return cb.CANCEL_INVITE_USER.parse(context.match).id == meeting_id


async def send_invite_screen(context: TMitupContext, user: User, view: MitupView):
    """Send the invite's next screen, which from then on is the only one whose buttons act."""
    message = await context.api.send_message_to_user(user=user, view=view)
    assert message is not None, "outside write mode the message is sent at once and returned"
    context.store_screen(ContextId.INVITE_USERS, message.message_id)


async def enter_name_step(
    context: TMitupContext, user: User, meeting_id: int, *, error: RichContent | None = None
) -> ConversationInviteState:
    """Ask the caller, in their private chat, for the name of the person to add, under what was wrong
    with their last answer if anything."""
    view = views.factory.request_information_with_cancel_view(
        views.RenderContext(lang=user.lang),
        message=MeetingInviteMessages.PROMPT.rich(lang=user.lang),
        callback_data=cb.CANCEL_INVITE_USER.with_id(meeting_id),
    )
    if error is not None:
        view = view.with_context(error)
    await send_invite_screen(context, user, view)
    context.store_meeting_id(ContextId.INVITE_USERS, meeting_id)
    return ConversationInviteState.NAME


async def landing_with_reason(
    session: AsyncSession, update: Update, context: TMitupContext, user: User, reason: MessageBase
) -> MitupView:
    """The main menu for a member, the way into setup for anyone not onboarded yet, carrying *reason*."""
    return landing_view(
        guards.render_context(user, update, context),
        onboarded=user.status is UserStatus.MEMBER,
        message=reason.rich(lang=user.lang),
        counts=await user.meeting_counts(session),
    )


async def end_invitation(
    session: AsyncSession, update: Update, context: TMitupContext, user: User, reason: MessageBase
) -> int:
    """End the invite on the landing screen carrying *reason*. A tap has its screen replaced and a
    message gets a new one."""
    context.clean_user_data([ContextId.INVITE_USERS])
    view = await landing_with_reason(session, update, context, user, reason)
    if update.callback_query is not None:
        await context.api.edit_message(update, view)
    else:
        await context.api.send_message_to_user(user, view)
    return ConversationHandler.END


async def answer_with_invite_link(session: AsyncSession, update: Update, context: TMitupContext, meeting_id: int):
    """Answer a tap on a card outside the bot's chat with a deep link into it, signed for the tapper and
    this meeting, whose `/start` opens the invite there. No conversation state changes, so an invite
    already open in the bot's chat survives.

    Whoever holds the card may invite, with an account or without one, so the tapper resolves
    optionally.
    """
    tapper = guards.callback_query(update).from_user
    caller = await User.by_tg_user_id(session, tapper.id)
    if caller is not None and caller.status is UserStatus.DELETION_REQUESTED:
        caller = None
    caller_db_id = caller.db_id if caller is not None else None

    meeting = await guards.shared_meeting(
        session, caller, meeting_id, "invite users to a meeting", update, allow_anonymous=True
    )
    closed_message = invitations_closed_message(meeting, "entry", caller_db_id, conversation_state_cleared=False)
    if closed_message is not None:
        lang = caller.lang if caller is not None else locale_for_language_code(tapper.language_code)
        await context.api.answer_callback_query(update, text=closed_message.text(lang=lang), show_alert=True)
        return

    payload = invite_link.mint_invite_payload(context.bot_config.token, tapper.id, meeting_id, dt.datetime.now(dt.UTC))
    await context.api.answer_callback_query(update, url=bot_links.start_link(payload))
    log.info(INVITE_LINK_EVENT, user_id=caller_db_id, outcome="link_handed_out")


@HandlersRegistry.register_callback_query(
    MeetingHandlerId.INVITE_USERS_CALLBACK, callback_data=cb.INVITE, bindable=False, private_chat_only=False
)
@with_session
async def callback_query_invite_users(
    session: AsyncSession, update: Update, context: TMitupContext
) -> ConversationInviteState | int | None:
    callback_data = guards.valid_callback_data(cb.INVITE.parse(context.match), MeetingHandlerId.INVITE_USERS_CALLBACK)
    meeting_id = callback_data.id

    if not guards.in_bot_chat(update):
        return await answer_with_invite_link(session, update, context, meeting_id)

    user = await guards.current_user(update, session)

    # Cleared before the guard so a rejection cannot leave a previous attempt's meeting id behind for
    # the steps below; the ids this attempt needs are stored further down.
    context.clean_user_data([ContextId.INVITE_USERS])

    # The id is client-supplied, so the guard decides both that the meeting is there and that the
    # tapped message gives the caller a claim on it.
    meeting = await guards.shared_meeting(session, user, meeting_id, "invite users to a meeting", update)
    if (closed_message := invitations_closed_message(meeting, "entry", user.db_id)) is not None:
        await context.api.answer_callback_query(update, text=closed_message.text(lang=user.lang), show_alert=True)
        return ConversationHandler.END

    return await enter_name_step(context, user, meeting_id)


async def invite_link_follower(session: AsyncSession, update: Update) -> User:
    """Who followed the link. The invite comes before setup, so a newcomer gets the row onboarding would
    create, unfinished."""
    if (member := await guards.member_user(update, session)) is not None:
        return member
    user, _ = await get_or_create_onboarding_user(session, update, INVITE_KIND)
    return user


@with_session
async def refuse_invite_link(
    session: AsyncSession, update: Update, context: TMitupContext, refusal: invite_link.InviteLinkRefusal
):
    user = await invite_link_follower(session, update)
    # An expired link is the ordinary end of one; any other refusal is a link never valid for this user.
    level = logging.INFO if refusal is invite_link.InviteLinkRefusal.EXPIRED else logging.WARNING
    log.log(
        level,
        INVITE_LINK_EVENT,
        user_id=user.db_id,
        status=user.status.value,
        outcome="refused",
        reason=refusal.value,
    )
    view: MitupView | RichContent = PrivacyMessages.PENDING_DELETION_ALERT.rich(lang=user.lang)
    if user.status is not UserStatus.DELETION_REQUESTED:
        view = await landing_with_reason(session, update, context, user, MeetingInviteMessages.LINK_NOT_VALID)
    await context.api.send_message_to_user(user, view)


@HandlersRegistry.register_command(
    MeetingHandlerId.INVITE_USERS_LINK_CHECK,
    command="start",
    filters=StartPayloadFilter(INVITE_KIND),
    group=INVITE_LINK_CHECK_GROUP,
)
async def command_check_invite_link(update: Update, context: TMitupContext):
    """Pass on the meeting the link opens, or refuse the link and claim its `/start`, so no open flow
    takes it or ends on it.

    The refusal is best-effort: an error leaving this handler would let the `/start` through.
    """
    tg_user = update.effective_user
    assert tg_user is not None, "a private chat command always has a sender"
    payload = parse_start_payload(context.args)
    verdict = invite_link.verify_invite_token(
        context.bot_config.token,
        tg_user.id,
        payload.token if payload is not None else None,
        dt.datetime.now(dt.UTC),
    )
    if not isinstance(verdict, invite_link.InviteLinkRefusal):
        context.verified_invite_meeting_id = verdict
        return

    try:
        await refuse_invite_link(update, context, verdict)
    except Exception:
        log.warning(
            "Failed to deliver the invite link refusal to the user",
            exc_info=True,
            reason="invite_link_refusal_undeliverable",
        )
    raise ApplicationHandlerStop


@HandlersRegistry.register_command(
    MeetingHandlerId.INVITE_USERS_START_LINK,
    command="start",
    filters=StartPayloadFilter(INVITE_KIND),
    bindable=False,
)
@with_session
async def command_start_invite_link(
    session: AsyncSession, update: Update, context: TMitupContext
) -> ConversationInviteState | int:
    user = await invite_link_follower(session, update)
    if user.status is UserStatus.DELETION_REQUESTED:
        raise UserPendingDeletion(user.tg_user_id, user.lang)
    context.clean_user_data([ContextId.INVITE_USERS])

    meeting_id = context.verified_invite_meeting_id
    assert meeting_id is not None, "the link check runs first and claims every link it refuses"
    # The link stands in for the card tap that minted it, which `guards.shared_meeting` authorized, so
    # only the meeting's own state is checked again.
    meeting = await guards.conversation_meeting(
        session, user, meeting_id, "invite users to a meeting", flow_context=MeetingInviteMessages.FLOW_CONTEXT
    )
    if (closed_message := invitations_closed_message(meeting, "start_link", user.db_id)) is not None:
        return await end_invitation(session, update, context, user, closed_message)

    log.info(INVITE_LINK_EVENT, user_id=user.db_id, status=user.status.value, outcome="name_prompted")
    return await enter_name_step(context, user, meeting.db_id)


async def abort_invitation(
    session: AsyncSession,
    update: Update,
    context: TMitupContext,
    handler_id: MeetingHandlerId,
    callback_data: CallbackData,
) -> int:
    """Abort the invite flow, returning meeting owners to their meeting and ending it for everyone else.

    Owners are only returned to their meeting while it still allows invitations; when it is gone,
    full, or no longer accepting invitations it ends for them like for everyone else.

    ``callback_data`` is the callback-data class each registration is bound to, so parsing stays in
    sync with the registration even if a call site switches to a different class.
    """
    # load_collections: the owner branch below is decided with `user.own_meeting`.
    user = await guards.current_user(update, session, load_collections=True)

    meeting_id = guards.valid_callback_data(callback_data.parse(context.match), handler_id).id
    # An optional lookup, not an access check: it only picks the screen the cancellation lands on, and
    # the owner branch below re-decides ownership. A meeting that is gone simply falls to the menu.
    meeting = await Meetup.by_id(session, meeting_id, include_inactive=False)

    returns_to_meeting = (
        user.status is UserStatus.MEMBER
        and meeting is not None
        and invitations_open(meeting)
        and user.own_meeting(meeting_id) is not None
    )

    # No guard resolved this meeting — the lookup only picks a screen — so the id is named here.
    log.info(
        "Meeting invitation aborted",
        meeting_id=meeting_id,
        user_id=user.db_id,
        status=user.status.value,
        destination="meeting_view" if returns_to_meeting else "invitation_ended",
        reason="owner_returns_to_meeting" if returns_to_meeting else "meeting_unavailable_or_not_owner",
        conversation_state_cleared=True,
    )
    if not returns_to_meeting:
        return await end_invitation(session, update, context, user, MeetingInviteMessages.CANCELED)

    assert meeting is not None, "returns_to_meeting is only True once the lookup resolved"
    context.clean_user_data([ContextId.INVITE_USERS])
    message = MeetingInviteMessages.CANCELED.rich(lang=user.lang)
    await context.api.edit_message(update, meeting_views.view_for(meeting, user).with_context(message=message))
    return ConversationHandler.END


@HandlersRegistry.register_callback_query(
    MeetingHandlerId.INVITE_USERS_CANCEL_CALLBACK, callback_data=cb.CANCEL_INVITE_USER, bindable=False
)
@only_when(for_the_open_meeting)
@with_session
async def callback_query_cancel_invite_user(session: AsyncSession, update: Update, context: TMitupContext) -> int:
    return await abort_invitation(
        session, update, context, MeetingHandlerId.INVITE_USERS_CANCEL_CALLBACK, cb.CANCEL_INVITE_USER
    )


async def reject_long_name(context: TMitupContext, user: User, meeting_id: int, length: int) -> ConversationInviteState:
    limit = limits.GUEST_NAME_MAX_CHARS
    log.info(INVITE_NAME_REJECTED_EVENT, user_id=user.db_id, reason="too_long", input_length=length, limit=limit)
    error = MeetingInviteMessages.NAME_TOO_LONG.rich(lang=user.lang, length=length, limit=limit)
    return await enter_name_step(context, user, meeting_id, error=error)


@HandlersRegistry.register_message(
    MeetingHandlerId.INVITE_USERS_NAME_MESSAGE,
    filters=filters.TEXT & ~filters.COMMAND,
    bindable=False,
)
@with_session
async def invite_users_name_message_handler(
    session: AsyncSession, update: Update, context: TMitupContext
) -> ConversationInviteState | int:
    user = await guards.current_user(update, session)

    text = guards.message(update).text
    if text is None:  # pragma: no cover
        # This should not happen due to the filter applied to the handler
        log.warning("Abandoned the invite flow", user_id=user.db_id, reason="empty_invited_user_name")
        context.put_feature_metric(Feature.INVITE_USERS, name=MetricKey.ERROR)
        return ConversationHandler.END
    # The card gives each person one line, so a name sent over several is joined into one.
    invited_user_name = " ".join(text.split())

    with context.meeting_id(ContextId.INVITE_USERS, ensure_clean=False) as meeting_id:
        # flow_context: the user is typing a name in the bot chat, so a meeting that stops resolving
        # here replaces their prompt with a screen that says nothing about the invite they were in
        # the middle of. The sentence rejoins the two.
        meeting = await guards.conversation_meeting(
            session,
            user,
            meeting_id,
            "invite users to a meeting",
            flow_context=MeetingInviteMessages.FLOW_CONTEXT,
        )
        if (closed_message := invitations_closed_message(meeting, "name", user.db_id)) is not None:
            return await end_invitation(session, update, context, user, closed_message)
        if (length := len(invited_user_name)) > limits.GUEST_NAME_MAX_CHARS:
            return await reject_long_name(context, user, meeting.db_id, length)

        context.store_text(ContextId.INVITE_USERS, invited_user_name)
        message = MeetingInviteMessages.CONFIRMATION.rich(
            lang=user.lang, name=invited_user_name, meeting_title=title_content(meeting)
        )

        view = confirmation_view(
            guards.render_context(user, update, context),
            message=message,
            confirm_callback_data=cb.CONFIRM_INVITE_USER.with_id(meeting.db_id),
            decline_callback_data=cb.CANCEL_INVITE_USER.with_id(meeting.db_id),
        )

        await send_invite_screen(context, user, view)
        return ConversationInviteState.CONFIRMATION


@HandlersRegistry.register_message(
    MeetingHandlerId.INVITE_USERS_INVALID_NAME_MESSAGE, filters=~filters.TEXT, bindable=False
)
@with_session
async def invite_users_invalid_name_message_handler(
    session: AsyncSession, update: Update, context: TMitupContext
) -> ConversationInviteState:
    user = await guards.current_user(update, session)
    message = guards.message(update)
    log.info(
        INVITE_NAME_REJECTED_EVENT,
        user_id=user.db_id,
        reason="unsupported_input_kind",
        message_kind=message_kind(message),
    )
    error = None
    # A rich message reads as text to whoever sent it, so the question alone would not say what was wrong.
    if RichMessageFilter().filter(message):
        context.put_feature_metric(Feature.RICH_MESSAGE)
        error = CommonMessages.RICH_MESSAGE_NOT_SUPPORTED.rich(lang=user.lang)
    with context.meeting_id(ContextId.INVITE_USERS, ensure_clean=False) as meeting_id:
        return await enter_name_step(context, user, meeting_id, error=error)


def confirmed_invitation_screen(
    meeting: Meetup, user: User, guest_name: str, *, waiting_list: bool, inviter_on_meeting: bool
) -> tuple[str, MitupView]:
    """The screen a confirmed invite ends on, with the name its confirmation line gives it."""
    if user.status is not UserStatus.MEMBER:
        recorded = meeting_views.invitation_recorded_content(meeting, user.lang, guest_name, waiting_list=waiting_list)
        return "setup_offer", setup_offer_view(user.lang, recorded)

    # Only the owner and the people on the meeting are left holding its card.
    if inviter_on_meeting:
        message = MeetingInviteMessages.SUCCESS.rich(
            lang=user.lang, name=guest_name, meeting_title=title_content(meeting)
        )
        return "meeting_view", meeting_views.view_for(meeting, user).with_context(message=message)
    return "invitation_recorded", meeting_views.invitation_recorded_view(
        meeting, user.lang, guest_name, waiting_list=waiting_list
    )


@HandlersRegistry.register_callback_query(
    MeetingHandlerId.INVITE_USERS_CONFIRM_CALLBACK, bindable=False, callback_data=cb.CONFIRM_INVITE_USER
)
@only_when(on_the_latest_screen)
@with_session(write=True)
async def callback_query_confirm_user_invitation(session: AsyncSession, update: Update, context: TMitupContext) -> int:
    user = await guards.current_user(update, session)

    callback_data = guards.valid_callback_data(
        cb.CONFIRM_INVITE_USER.parse(context.match), MeetingHandlerId.INVITE_USERS_CONFIRM_CALLBACK
    )
    meeting_id = callback_data.id

    with context.meeting_id(ContextId.INVITE_USERS, ensure_clean=False) as authorized_meeting_id:
        if meeting_id != authorized_meeting_id:
            # The confirm button carries a client-supplied meeting id, so it is only honoured while it
            # still names the meeting authorized when this conversation was entered. Without this the
            # conversation state of any meeting could be redirected onto an arbitrary one.
            # The counter this emits is a security series; without a line beside it there is no way
            # to tell which meeting was aimed at from which conversation. Neither id is trusted, and
            # no guard has run yet, so both are named here.
            log.warning(
                "Meeting invitation blocked",
                meeting_id=meeting_id,
                authorized_meeting_id=authorized_meeting_id,
                user_id=user.db_id,
                reason="meeting_id_not_authorized",
                step="confirm",
                conversation_state_cleared=True,
            )
            context.emit_metric(MetricKey.UNAUTHORIZED_MEETING_CALLBACK, include_handler_properties=False)
            return await end_invitation(session, update, context, user, MeetingInviteMessages.MEETING_NOT_FOUND)

    with context.text(ContextId.INVITE_USERS, ensure_clean=True) as invited_user_name:
        # lock: the fullness check and the membership insert below must happen under the per-meeting
        # row lock. The earlier steps only pre-validate and must not hold it across the user's typing.
        meeting = await guards.conversation_meeting(session, user, meeting_id, "invite users to a meeting", lock=True)
        if (closed_message := invitations_closed_message(meeting, "confirm", user.db_id)) is not None:
            return await end_invitation(session, update, context, user, closed_message)

        inviter_on_meeting = meeting.is_owned_by(user) or meeting.has_participant(user.db_id)

        # invitations_closed_message validated join_allowed under the per-meeting row lock we still
        # hold, so add_participant cannot come back empty here — a None from racy_flush can only
        # mean the uniqueness constraint rejected a duplicate membership.
        invited_user = User(first_name=invited_user_name, tg_user_id=-1, status=UserStatus.JOINED_ONLY)
        joined_link = await racy_flush(
            session,
            lambda: meeting.add_participant(invited_user, invited_by=user),
            constraint=JOINED_USERS_UNIQUE_CONSTRAINT,
        )
        if joined_link is None:
            # A concurrent update already registered this participant; the joined_users unique
            # constraint rejected our duplicate. No-op: report the existing membership instead of
            # emitting a fault, leaving the transaction consistent.
            log.info(
                "Meeting invitation confirmed",
                inviter_user_id=user.db_id,
                invited_user_name_len=len(invited_user_name),
                outcome="duplicate_race",
                reason="unique_constraint_conflict",
            )
            return await end_invitation(session, update, context, user, MeetingJoinMessages.JOIN_ALREADY_JOINED)

        # The birth record of a placeholder User (tg_user_id=-1) that the delete and kick-out paths
        # later destroy outright: without this line those rows have neither an origin nor an owner.
        # The name the inviter typed is theirs to keep, so only its length travels.
        destination, view = confirmed_invitation_screen(
            meeting,
            user,
            invited_user_name,
            waiting_list=joined_link.is_waiting_list,
            inviter_on_meeting=inviter_on_meeting,
        )
        log.info(
            "Meeting invitation confirmed",
            inviter_user_id=user.db_id,
            invited_user_id=invited_user.id,
            invited_user_name_len=len(invited_user_name),
            is_waiting_list=joined_link.is_waiting_list,
            destination=destination,
            outcome="membership_created",
        )
        await context.api.edit_message(update=update, view=view)
        # The tapped prompt is never a tracked card, so this cannot draw over the screen above.
        await context.api.update_meeting_messages(meeting=meeting)

        # Clean the stored data related to the conversation
        context.clean_user_data([ContextId.INVITE_USERS])

    return ConversationHandler.END


@HandlersRegistry.register_callback_query(
    MeetingHandlerId.INVITE_USERS_DECLINE_CALLBACK, bindable=False, callback_data=cb.CANCEL_INVITE_USER
)
@only_when(for_the_open_meeting)
@with_session
async def callback_query_decline_user_invitation(session: AsyncSession, update: Update, context: TMitupContext) -> int:
    return await abort_invitation(
        session, update, context, MeetingHandlerId.INVITE_USERS_DECLINE_CALLBACK, cb.CANCEL_INVITE_USER
    )


HandlersRegistry.register_conversation_handler(
    MeetingHandlerId.INVITE_USERS_CONVERSATION,
    entry_points_handler_names=[MeetingHandlerId.INVITE_USERS_CALLBACK, MeetingHandlerId.INVITE_USERS_START_LINK],
    states={
        ConversationInviteState.NAME: [
            MeetingHandlerId.INVITE_USERS_NAME_MESSAGE,
            MeetingHandlerId.INVITE_USERS_INVALID_NAME_MESSAGE,
            MeetingHandlerId.INVITE_USERS_CANCEL_CALLBACK,
        ],
        ConversationInviteState.CONFIRMATION: [
            MeetingHandlerId.INVITE_USERS_NAME_MESSAGE,
            MeetingHandlerId.INVITE_USERS_CONFIRM_CALLBACK,
            MeetingHandlerId.INVITE_USERS_DECLINE_CALLBACK,
        ],
    },
    fallbacks=[],
    per_chat=False,
)
