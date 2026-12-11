from sqlmodel.ext.asyncio.session import AsyncSession
from telegram import Update

from mitup_bot import guards, views
from mitup_bot.db import with_session
from mitup_bot.handlers import HandlersRegistry
from mitup_bot.handlers.utils import Screen, ScreenDelivery, log_screen_shown
from mitup_bot.mitup_types import TMitupContext
from mitup_bot.models.users import UserStatus
from mitup_bot.utils import callbacks as cb

from .enums import MainMenuHandlerId


@HandlersRegistry.register_callback_query(
    MainMenuHandlerId.MAIN_MENU_CALLBACK, callback_data=cb.MAIN_MENU, bindable=True
)
@with_session
async def callback_query_main_menu(session: AsyncSession, update: Update, context: TMitupContext):
    context.clean_all_user_data(reason="main_menu_navigation")

    # The menu sizes its list chips with counting queries, never by traversing the
    # meetups/joined_links collections, so skip loading them.
    user = await guards.current_user(update, session)
    onboarded = user.status is UserStatus.MEMBER
    view = views.factory.landing_view(
        guards.render_context(user, update, context), onboarded=onboarded, counts=await user.meeting_counts(session)
    )

    log_screen_shown(user, Screen.MAIN_MENU if onboarded else Screen.SETUP_OFFER, ScreenDelivery.EDIT)
    await context.api.edit_message(update=update, view=view)
