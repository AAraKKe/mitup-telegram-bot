import asyncio
from dataclasses import dataclass
from enum import StrEnum, auto
from typing import Any

import structlog
from rich.console import Console
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from telegram import Update
from telegram.error import BadRequest

from mitup_bot import bot_links, db, guards
from mitup_bot.api_wrapper import PRIVATE_MESSAGE_REFUSED_EVENT, unreachable_caller_reason
from mitup_bot.config import Env
from mitup_bot.custom_context import fault_fields_from_update
from mitup_bot.exceptions import (
    ContextPropertyNotSetError,
    InactiveUserInteraction,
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
from mitup_bot.handlers.utils import CONTEXT_LOST_EVENT, RecoveryReason
from mitup_bot.keyboards import Keyboard
from mitup_bot.mitup_types import TMitupContext
from mitup_bot.models import User
from mitup_bot.models.users import InactiveReason, UserStatus
from mitup_bot.monitoring import MetricKey
from mitup_bot.monitoring.units import MetricUnit
from mitup_bot.translations import TranslationEngine, locale_for_language_code
from mitup_bot.utils.messages import CommonMessages, MeetingDisplayMessages, PrivacyMessages
from mitup_bot.utils.rich_message import RichContent
from mitup_bot.views import MitupView, RenderContext, factory

console = Console()

log = structlog.get_logger(__name__)

# Errors that can be suppressed and ignored
SUPPRESSED_EXCEPTIONS: dict[type, set[str]] = {
    BadRequest: {
        # This happens when a message is deleted
        "Message to edit not found",
    }
}

# The shared-surface rejections that carry a counter of their own. A tap on a card whose meeting is
# gone or finished is a normal state transition, so only the unauthorised tap — a claim the caller
# never held — is metered; `Rejected meeting action` carries the rest under its `reason`.
SHARED_MEETING_METRICS: dict[type, MetricKey] = {
    SharedMeetingDeniedError: MetricKey.UNAUTHORIZED_MEETING_CALLBACK,
}


class MeetingRejectionReason(StrEnum):
    """Machine key telling the meeting rejections apart under one event name."""

    MEETING_NOT_FOUND = auto()
    MEETING_NOT_OWNED = auto()
    MEETING_INACTIVE_AND_OWNED = auto()
    MEETING_FINISHED = auto()
    SHARED_MESSAGE_STALE = auto()
    SHARED_TAP_UNAUTHORIZED = auto()
    SHARED_MEETING_FINISHED = auto()


MEETING_REJECTION_REASONS: dict[type, MeetingRejectionReason] = {
    MeetingGoneError: MeetingRejectionReason.MEETING_NOT_FOUND,
    MeetingNotOwnedError: MeetingRejectionReason.MEETING_NOT_OWNED,
    MeetingInactiveOwnerError: MeetingRejectionReason.MEETING_INACTIVE_AND_OWNED,
    MeetingFinishedError: MeetingRejectionReason.MEETING_FINISHED,
    SharedMeetingGoneError: MeetingRejectionReason.SHARED_MESSAGE_STALE,
    SharedMeetingDeniedError: MeetingRejectionReason.SHARED_TAP_UNAUTHORIZED,
    SharedMeetingFinishedError: MeetingRejectionReason.SHARED_MEETING_FINISHED,
}

# The reactivation prompt and the two finished screens are what a healthy system produces, so they
# are narrative. The others mean somebody tapped a button that should not have worked.
MEETING_REJECTIONS_AT_INFO: frozenset[type] = frozenset(
    {MeetingInactiveOwnerError, MeetingFinishedError, SharedMeetingFinishedError}
)


@dataclass(frozen=True)
class FaultOutcome:
    """How the invocation ended, handed back to the wrapper that owns the `FAULT` emission.

    `FAULT` has a single writer per invocation, so a classification made here travels back as a
    value instead of a second write to the series. `properties` carries whatever only this module
    knows about the failure, such as the exception class on a genuine fault. `keeps_flow` says the caller
    was left where they were and told to try again, so the flow they are in has to stay open.
    """

    value: float
    properties: dict[str, Any] | None = None
    keeps_flow: bool = False


# Every classification this module makes short of a genuine fault closes the interaction as a
# completed one, exactly like a handler that ran to the end.
HANDLED_OUTCOME = FaultOutcome(0)


def write_phase_fields(state: db.WriteState | None) -> dict[str, object]:
    """Where a failure sits relative to the transaction, when it happened inside a write.

    Without them the fault line reads as a failed action for a write that landed and only failed
    to render afterwards. A read-only handler runs in no critical section and carries neither.
    """
    if state is None:
        return {}
    return {"phase": state.phase.value, "committed": state.committed}


def fault_error_type(error: Exception) -> str:
    """Name `error`'s class the way a fault record carries it.

    The class rides as a property rather than as part of the metric name: a name minted from a
    runtime value opens a separately-billed CloudWatch series per class, and none of them is charted
    or alarmed. Shared with the registry, which names the same fault when this module cannot.
    """
    return f"{type(error).__module__}.{type(error).__qualname__}"


@db.with_session
async def handle_inactive_user(session: AsyncSession, tg_user_id: int):
    """Flip the user who just proved unreachable from MEMBER to LEFT.

    The transition is what the purge job later acts on, so all three outcomes are recorded: the
    flip itself, a row the lookup could not find, and a user who was not a MEMBER. The
    event name is shared with every other producer of MEMBER→LEFT so one filter finds them all.
    """
    # InactiveUserInteraction carries the TELEGRAM user id (see the api_wrapper raise sites);
    # filtering on the internal primary key silently matched nothing — or the wrong user.
    user = (await session.exec(select(User).where(User.tg_user_id == tg_user_id))).first()
    if user is None:
        log.warning("Could not mark an unknown user inactive", tg_user_id=tg_user_id, reason="user_row_not_found")
        return

    previous_status = user.status
    if not user.mark_inactive(InactiveReason.INTERACTION_UNREACHABLE):
        log.info(
            "Skipped marking user inactive",
            tg_user_id=tg_user_id,
            reason="already_inactive",
            previous_status=previous_status.value,
        )
        return


async def handle_pending_deletion_user(context: TMitupContext, error: UserPendingDeletion):
    """Answer the interaction with the pending-deletion alert and do nothing else.

    The account is about to be purged, so no screen is rebuilt and no state is touched. Delivery is
    best-effort like ``notify_guard_error``: a failure here must not escape as a second fault.
    """
    update = context.telegram_update
    if update is None:
        return

    try:
        if update.callback_query is not None:
            await context.api.answer_callback_query(
                update=update, text=PrivacyMessages.PENDING_DELETION_ALERT.text(lang=error.lang), show_alert=True
            )
        elif update.inline_query is not None:
            await context.api.answer_inline_query(update=update, results=[], cache_time=0)
        elif can_reply_in_bot_chat(update):
            await context.api.send_message(
                update=update, view=PrivacyMessages.PENDING_DELETION_ALERT.rich(lang=error.lang)
            )
    except Exception:
        log.warning(
            "Failed to deliver the pending-deletion notice to the user",
            exc_info=True,
            reason="pending_deletion_notice_undeliverable",
        )


def unregistered_caller_lang(update: Update) -> str:
    """The language to answer a caller with no account row in.

    The row that would carry a stored language is gone, so the client's `language_code` is the only
    signal left; it is normalized to a supported locale exactly as it is at registration.
    """
    tg_user = update.effective_user
    return locale_for_language_code(tg_user.language_code if tg_user is not None else None)


async def answer_tap_silently(context: TMitupContext, update: Update):
    """Stop the spinner on a tapped button whose screen is being replaced, with no text of its own.

    The replacement already says what happened, so an alert on top would only repeat it and ask to
    be dismissed. It is best-effort and independent of the replacement: a refused answer must not
    keep the screen from being replaced, and the other way round.
    """
    try:
        await context.api.answer_callback_query(update=update, text="", show_alert=False)
    except Exception:
        log.warning("Failed to answer the tapped button", exc_info=True, reason="tap_answer_undeliverable")


async def replace_tapped_screen(context: TMitupContext, update: Update, view: MitupView | RichContent):
    """Put `view` where the tapped button was and stop its spinner, side by side, so a slow answer never
    delays the screen and neither failure affects the other.

    A message Telegram no longer gives the bot cannot be edited, so in the bot's own chat the screen goes
    out as a new message.
    """
    answer = asyncio.create_task(answer_tap_silently(context, update))
    try:
        if update.effective_message is None and guards.in_bot_chat(update):
            await context.api.send_message(update=update, view=view)
        else:
            await context.api.edit_message(update=update, view=view)
    finally:
        await answer


async def handle_user_not_found(context: TMitupContext, update: Update):
    """Tell a caller in the bot's own chat how to get their account back, and touch nothing else.

    There is no account to act on, so no state is read or written. A tapped screen is replaced by
    the notice alone and the tap is answered silently: every button on it resolves through the missing
    row and would be answered with this same notice, so the only way forward is the /start the text
    names. A message update has no screen of ours to replace, so the notice arrives as a fresh reply.

    Delivery is best-effort like ``notify_guard_error``: a failure here must not escape as a second
    fault.
    """
    log.warning("Rejected interaction from unregistered user", reason="user_row_not_found")

    try:
        notice = CommonMessages.ACCOUNT_NOT_FOUND.rich(lang=unregistered_caller_lang(update))
        if update.callback_query is not None:
            await replace_tapped_screen(context, update, notice)
        else:
            await context.api.send_message(update=update, view=notice)
    except Exception:
        log.warning(
            "Failed to deliver the missing-account notice to the user",
            exc_info=True,
            reason="account_notice_undeliverable",
        )


async def handle_unreachable_user(context: TMitupContext, update: Update, reason: UnreachableCallerReason):
    """Answer the tap of a caller whose own chat refused the bot's message, and record them unreachable.

    The answer goes first so a database failure cannot leave the button loading.
    """
    log.warning(PRIVATE_MESSAGE_REFUSED_EVENT, reason=reason.value)

    await answer_unreachable_tap(context, update, reason)
    if (tg_user := update.effective_user) is not None:
        await handle_inactive_user(tg_user.id)


async def answer_unreachable_tap(context: TMitupContext, update: Update, reason: UnreachableCallerReason):
    """Tell the person who tapped why the bot cannot message them.

    Taps keep arriving while every send is refused, so the alert is the only reply Telegram still
    delivers. Delivery is best-effort, like every other render in this module.
    """
    if update.callback_query is None:
        return

    try:
        lang = await stored_or_client_lang(update)
        if reason is UnreachableCallerReason.BOT_BLOCKED_BY_USER:
            text = CommonMessages.BOT_BLOCKED_ALERT.text(lang=lang)
        else:
            text = CommonMessages.CHAT_NOT_STARTED_ALERT.text(lang=lang, bot_handle=bot_links.bot_handle())
        await context.api.answer_callback_query(update=update, text=text, show_alert=True)
    except Exception:
        log.warning(
            "Failed to deliver the unreachable-user alert to the user",
            exc_info=True,
            reason="unreachable_alert_undeliverable",
        )


def can_reply_in_bot_chat(update: Update) -> bool:
    """Whether `update` is a message or a tap in the caller's own chat with the bot, the one chat the
    bot may write a new message into while answering an error.

    A membership change in that chat carries no message to answer, so it does not count; a tap on an
    inaccessible message has no `effective_message` but still counts.
    """
    return guards.in_bot_chat(update) and (update.callback_query is not None or update.effective_message is not None)


async def answer_in_place(context: TMitupContext, update: Update, *, database_down: bool):
    """Say that something went wrong and leave every screen, flow and chat as it is.

    A tap gets the unexpected-error alert, an inline query gets no results, which clears its spinner,
    and a message in the bot's own chat gets the same text as a reply; any other update gets nothing.
    `database_down` takes the client's language instead of waiting for the database once more.
    """
    if update.inline_query is not None:
        await context.api.answer_inline_query(update=update, results=[], cache_time=0)
        return
    if update.callback_query is None and not can_reply_in_bot_chat(update):
        return

    lang = unregistered_caller_lang(update) if database_down else await stored_or_client_lang(update)
    if update.callback_query is not None:
        await context.api.answer_callback_query(
            update=update, text=CommonMessages.UNEXPECTED_ERROR_ALERT.text(lang=lang), show_alert=True
        )
    else:
        await context.api.send_message(update=update, view=CommonMessages.UNEXPECTED_ERROR_ALERT.rich(lang=lang))


async def stored_or_client_lang(update: Update) -> str:
    """The language on the caller's account row, or their client's when there is no row or it cannot be read."""
    try:
        lang = await stored_lang(update)
    except Exception:
        log.warning("Fell back to the client language", exc_info=True, reason="stored_lang_unreadable")
        lang = None
    return lang or unregistered_caller_lang(update)


def meeting_access_view(error: MeetingAccessError, ctx: RenderContext) -> MitupView:
    """Build the screen that answers a meeting rejection, one per rejection reason.

    A rejection raised mid-flow carries a `flow_context`, which is added as one sentence at the end of
    the screen's description: the screen alone says what happened to the meeting, not which of the
    user's own steps it interrupted. It is the same single reply either way — a rejection without a
    flow context renders exactly the screen its reason stands for.
    """
    match error:
        case MeetingGoneError():
            view = factory.deleted_meeting_view(ctx, back_rows=error.keyboard)
        case MeetingInactiveOwnerError():
            view = factory.reactivation_prompt_view(ctx, meeting_id=error.meeting_id, back_rows=error.keyboard)
        case MeetingFinishedError():
            view = MitupView(
                message=MeetingDisplayMessages.FINISHED_BANNER.rich(lang=ctx.lang),
                menu=factory.main_menu_back_rows(ctx.lang),
            )
        case _:
            view = factory.main_menu_view(ctx)

    if error.flow_context is None:
        return view
    return view.with_footnote(error.flow_context.rich(lang=error.lang))


def shared_banner_keyboard(update: Update, lang: str) -> Keyboard:
    """The rows a state banner carries in the chat the tapped card sits in.

    In the bot's own chat the banner is the whole screen the user is left looking at, so it offers the
    way back to the main menu. Anywhere else the card sits in a conversation between people: the
    banner replaces it in place, keyboard-free, and the main menu is not a screen that belongs there.
    """
    return factory.main_menu_back_rows(lang) if guards.in_bot_chat(update) else []


async def deliver_shared_meeting_answer(context: TMitupContext, update: Update, error: SharedMeetingError):
    """Answer a tap on a meeting card the caller can no longer act through.

    A denial leaves the card alone and says so in an alert: it is answered with the deleted-meeting
    copy, so a rejection reveals nothing about the meeting's state — only that the id resolves, which
    sequential ids give away anyway. The other two rejections mean the card itself is out of date, so
    it is replaced by the banner naming the state its meeting is in, keyboarded by
    `shared_banner_keyboard`.
    """
    if isinstance(error, SharedMeetingDeniedError):
        await context.api.answer_callback_query(
            update=update,
            text=MeetingDisplayMessages.DELETED_BANNER.text(lang=error.lang),
            show_alert=True,
        )
        return

    banner = (
        MeetingDisplayMessages.FINISHED_BANNER
        if isinstance(error, SharedMeetingFinishedError)
        else MeetingDisplayMessages.DELETED_BANNER
    )
    await replace_tapped_screen(
        context,
        update,
        MitupView(message=banner.rich(lang=error.lang), menu=shared_banner_keyboard(update, error.lang)),
    )


async def deliver_meeting_access_screen(context: TMitupContext, update: Update, error: MeetingAccessError):
    """Send the rejection screen in the shape this update can carry.

    A shared surface answers on the card that was tapped, whatever the update looks like. Everywhere
    else the shape follows the update: a callback query replaces the screen the button sits on, and a
    message update has no message of ours to replace, so the rejection arrives as a fresh reply.
    """
    if isinstance(error, SharedMeetingError):
        await deliver_shared_meeting_answer(context, update, error)
        return

    view = meeting_access_view(error, RenderContext(lang=error.lang, is_admin=guards.is_admin(update, context)))
    if update.callback_query is not None:
        await replace_tapped_screen(context, update, view)
    else:
        await context.api.send_message(update=update, view=view)


def log_meeting_rejection(error: MeetingAccessError):
    """Record the rejection under one constant event name, whichever screen answers it.

    An interpolated message would make the `event` value itself vary and leave the rejections
    uncountable, so they are told apart by `reason`, and the level separates an anomaly from a
    screen the system is supposed to produce.
    """
    logger = log.info if type(error) in MEETING_REJECTIONS_AT_INFO else log.warning
    logger(
        "Rejected meeting action",
        meeting_id=error.meeting_id,
        action=error.action,
        error_type=fault_error_type(error),
        reason=MEETING_REJECTION_REASONS[type(error)].value,
    )


async def handle_meeting_access_error(context: TMitupContext, error: MeetingAccessError):
    """Answer a caller `guards.meeting` stopped.

    Acting on a meeting that is gone, inactive or somebody else's is what a stale button produces,
    not a code fault: the rejection is counted on its own series and the interaction closes as a
    completed one.

    Delivery is best-effort, like every other render in this module: an exception raised here has no
    handler left above it and would reach `process_update` as a second, unhandled fault.
    """
    log_meeting_rejection(error)

    update = context.telegram_update
    if update is None:
        # No update means no interaction: there is nothing to answer.
        return

    if isinstance(error, MeetingNotOwnedError):
        context.emit_metric(MetricKey.MEETING_NOT_OWNED, 1, unit=MetricUnit.COUNT)
    if (shared_metric := SHARED_MEETING_METRICS.get(type(error))) is not None:
        context.emit_metric(shared_metric, include_handler_properties=False)

    try:
        await deliver_meeting_access_screen(context, update, error)
    except Exception:
        log.warning(
            "Failed to deliver the meeting rejection screen to the user",
            exc_info=True,
            reason="meeting_rejection_undeliverable",
        )


def should_ignore_error(error: Exception) -> bool:
    if type(error) not in SUPPRESSED_EXCEPTIONS:
        return False

    return str(error) in SUPPRESSED_EXCEPTIONS[type(error)]


@db.with_session
async def stored_caller(session: AsyncSession, update: Update | None) -> User | None:
    """The caller's account row, or None when there is none to read."""
    if update is not None and update.effective_user:
        return await User.by_tg_user_id(session, update.effective_user.id)
    return None


async def stored_lang(update: Update | None) -> str | None:
    """Best-effort lookup of the language on the caller's account row.

    `None` means there was no row to read one from, which is a different answer from a row whose
    language happens to be the project default: a caller with no row still has the client's
    `language_code` left to fall back to, and only this shape lets a caller distinguish the two.
    """
    return caller.lang if (caller := await stored_caller(update)) is not None else None


async def resolve_lang(update: Update | None) -> str:
    """Best-effort lookup of the effective user's language.

    Falls back to the project default language when the update, user, or DB record is missing.
    """
    return await stored_lang(update) or TranslationEngine.FALLBACK_LANG


async def send_guard_notification(context: TMitupContext, update: Update, message: CommonMessages):
    caller = await stored_caller(update)
    lang = caller.lang if caller is not None else TranslationEngine.FALLBACK_LANG
    onboarded = caller is None or caller.status is UserStatus.MEMBER
    # `message` talks about the main menu, which the way into setup does not show.
    notice = message if onboarded else CommonMessages.UNEXPECTED_ERROR_ALERT
    # This runs in the best-effort guard-error path (wrapped in try/except upstream), and both
    # update and context are available here, so an admin keeps seeing the Admin row on the redirect.
    view = factory.landing_view(
        RenderContext(lang=lang, is_admin=guards.is_admin(update, context)),
        onboarded=onboarded,
        message=notice.rich(lang=lang),
    )
    if update.callback_query is not None:
        await answer_tap_silently(context, update)
    await context.api.send_message(update=update, view=view)
    # The notice says the person left what they were doing, so no open flow may take their next message.
    context.end_conversations()


async def notify_guard_error(
    context: TMitupContext,
    message: CommonMessages = CommonMessages.UNEXPECTED_ERROR,
    *,
    database_down: bool = False,
):
    """Send the user back to the main menu with ``message`` in their own chat with the bot, or to the way
    into setup when they have not set the bot up, and answer anywhere else through `answer_in_place`;
    never raises.

    Choosing that screen needs the account, so the bot's own chat is answered in place too when the
    database cannot be read; `database_down` says the failure being answered already showed it.

    A failure here has no handler left above it and would reach ``process_update`` as a second,
    unhandled fault, so it is logged and swallowed.
    """
    update = context.telegram_update
    if update is None:
        return

    try:
        if database_down or not can_reply_in_bot_chat(update):
            await answer_in_place(context, update, database_down=database_down)
            return
        try:
            await send_guard_notification(context, update, message)
        except db.UNAVAILABLE_ERRORS:
            await answer_in_place(context, update, database_down=True)
    except Exception:
        log.warning(
            "Failed to deliver the error notice to the user",
            exc_info=True,
            reason="error_notice_undeliverable",
        )


async def handler(context: TMitupContext, error: Exception, env: Env) -> FaultOutcome:
    """Answer every exception a handler raises, and classify the invocation for its `FAULT` sample.

    The caller owns the emission, so each branch here returns the value that closes the invocation
    rather than writing the series itself — see `FaultOutcome`.
    """

    if should_ignore_error(error):
        return HANDLED_OUTCOME

    update = context.telegram_update

    # The refused user can be somebody else, such as a meeting owner, and then the tap has nothing to
    # do with the refusal. The answer goes first so a database failure cannot leave the button loading.
    if isinstance(error, InactiveUserInteraction) and error.private:
        if update is not None and update.effective_user is not None and update.effective_user.id == error.tg_user_id:
            await answer_unreachable_tap(context, update, error.reason)
        await handle_inactive_user(error.tg_user_id)
        return HANDLED_OUTCOME

    # An expected business state, not a fault: answer with the standardized alert and stop before
    # the fault classification below.
    if isinstance(error, UserPendingDeletion):
        await handle_pending_deletion_user(context, error)
        return HANDLED_OUTCOME

    # An account row that no longer resolves is what the deletion and cleanup runs leave behind, and
    # every button its owner is still holding goes through it. In the caller's own chat with the bot
    # that is an expected business state, answered with the notice naming the /start that puts them
    # back. Every other surface serves an unregistered caller itself before any code that can raise
    # this runs, so one arriving from there means the path was left unguarded: it falls through to the
    # fault classification below, where the caller gets an alert instead of a /start that would land in
    # somebody else's chat.
    if isinstance(error, UserNotFound) and update is not None and can_reply_in_bot_chat(update):
        await handle_user_not_found(context, update)
        return HANDLED_OUTCOME

    # A refused send into the caller's own chat (a blocked bot, a chat never opened, or an account
    # that no longer exists) is the same expected state a refused proactive DM reports as
    # InactiveUserInteraction, except here there is a live interaction to answer. The same
    # errors from any other chat stay faults.
    if (
        (unreachable_reason := unreachable_caller_reason(error)) is not None
        and update is not None
        and guards.in_bot_chat(update)
    ):
        await handle_unreachable_user(context, update, unreachable_reason)
        return HANDLED_OUTCOME

    # The meeting guard's rejections carry their own screen, so they are answered here and stop
    # before the fault classification below. A bot-chat rejection from outside the bot chat means
    # the path skipped `guards.shared_meeting`, so it is a fault.
    if isinstance(error, MeetingAccessError) and (
        isinstance(error, SharedMeetingError) or update is None or can_reply_in_bot_chat(update)
    ):
        await handle_meeting_access_error(context, error)
        return HANDLED_OUTCOME

    # A step's stored context is missing while its conversation is live. A restart cannot cause
    # this, as conversation state and user data sit in memory and go together; the backstop has its
    # own metric, bypasses the fault alarms and leaves the user on the main menu.
    if isinstance(error, ContextPropertyNotSetError):
        log.warning(CONTEXT_LOST_EVENT, exc_info=error, reason=RecoveryReason.CONVERSATION_CONTEXT_MISSING.value)
        context.emit_metric(MetricKey.CONTEXT_LOST, 1)
        await notify_guard_error(context, CommonMessages.CONTEXT_LOST)
        return HANDLED_OUTCOME

    error_type = fault_error_type(error)

    # The log-side record of the fault, and the only plane that carries the trigger and its context
    # (what the user did, plus who/where — see fault_fields_from_update): it is written once, on
    # failure, while a metric property rides every record of the flush window. The line runs inside
    # the handler's bound contextvars, so it carries flow/handler/update_id/tg_user_id — the
    # correlation the EMF Fault record lacks. exc_info is passed explicitly rather than read from
    # the ambient exception state, which the awaits above may have replaced.
    update_payload = fault_fields_from_update(update) if update else None
    write_state = db.current_write_state()
    log.error(
        "An error occurred while handling the update",
        exc_info=error,
        error_type=error_type,
        update_payload=update_payload,
        **write_phase_fields(write_state),
    )

    # A fault leaves the user stranded mid-action, so they are told; only their own chat with the bot
    # gets a new message.
    database_down = isinstance(error, db.UNAVAILABLE_ERRORS)
    await notify_guard_error(context, database_down=database_down)

    # A write that landed must not run a second time, so its flow ends as it does after any other fault.
    landed = write_state is not None and write_state.committed
    return FaultOutcome(1, {"error_type": error_type}, keeps_flow=database_down and not landed)
