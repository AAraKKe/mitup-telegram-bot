import structlog
from telegram import Update

from mitup_bot import guards
from mitup_bot.mitup_types import TMitupContext
from mitup_bot.models.users import UserStatus
from mitup_bot.utils.messages import CommonMessages
from mitup_bot.views import RenderContext, factory

from .error_handler import answer_tap_silently, replace_tapped_screen, stored_caller, unregistered_caller_lang

log = structlog.get_logger(__name__)

STALE_CONVERSATION_EVENT = "Answered a stale conversation button"


async def answer_stale_conversation_button(context: TMitupContext, update: Update):
    """Take over a prompt its conversation no longer answers, leaving the caller on the main menu, or on
    the way into setup when they have not set the bot up.

    The tapped button still delivers its query, but only the conversation step that sent it can act
    on it, so the prompt it sits on is replaced by that screen with a note saying why: that is what
    takes the unusable buttons off the screen. Conversation prompts only ever live in the bot's
    own chat, so the message is always ours to replace.

    A second press of the button the flow handled last is only answered: its message already shows the outcome.

    Delivery is best-effort: the tapped message may be gone or no longer editable, and an
    exception raised by it would put the invocation on the fault path this answer exists to
    keep it off. An account that cannot be read is a fault, and the error handler answers it.
    """
    if context.repeats_last_flow_tap(guards.callback_query(update)):
        await answer_tap_silently(context, update)
        log.info(STALE_CONVERSATION_EVENT, outcome="outcome_screen_kept")
        return

    caller = await stored_caller(update)
    try:
        lang = caller.lang if caller is not None else unregistered_caller_lang(update)
        onboarded = caller is None or caller.status is UserStatus.MEMBER
        notice = CommonMessages.STALE_BUTTONS_NOTICE if onboarded else CommonMessages.STALE_BUTTONS_BEFORE_SETUP
        view = factory.landing_view(
            RenderContext(lang=lang, is_admin=guards.is_admin(update, context)),
            onboarded=onboarded,
            message=notice.rich(lang=lang),
        )
        await replace_tapped_screen(context, update, view)
    except Exception:
        log.warning(
            "Failed to deliver the stale-buttons notice to the user",
            exc_info=True,
            reason="stale_buttons_notice_undeliverable",
        )
        return

    log.info(STALE_CONVERSATION_EVENT, outcome="prompt_replaced")
