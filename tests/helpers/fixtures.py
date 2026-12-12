import datetime as dt
from dataclasses import dataclass
from unittest import mock

from cryptography.fernet import Fernet
from pydantic import SecretStr
from telegram import (
    CallbackQuery,
    Chat,
    ChatJoinRequest,
    ChosenInlineResult,
    Document,
    InlineQuery,
    Location,
    Message,
    MessageEntity,
    PhotoSize,
    Update,
)
from telegram import User as TgUser
from telegram.ext import Application, ApplicationBuilder, ContextTypes, ExtBot

from mitup_bot.callback_data import CallbackData
from mitup_bot.config import BotConfig, PatreonConfig
from mitup_bot.custom_context import BOT_CONFIG_KEY, MitupContext, MitupUserData
from mitup_bot.models import (
    Broadcast,
    JoinedUsers,
    Meetup,
    MeetupLocation,
    PatreonCreatorToken,
    PatreonWebhook,
    Settings,
    SupporterSubscription,
    User,
)
from mitup_bot.models import Message as MeetupMessage
from mitup_bot.models.broadcasts import BroadcastStatus
from mitup_bot.models.users import UserStatus
from mitup_bot.supporter import SupporterLevel
from tests.helpers.constants import (
    DEFAULT_CHAT_ID,
    DEFAULT_INLINE_MESSAGE_ID,
    DEFAULT_MESSAGE_ID,
    DEFAULT_TEST_DATE,
    DEFAULT_TG_USER_PARAMS,
)


@dataclass
class UpdateRequest:
    """
    A data class representing a Telegram update we want injected as a fixture.

    Every type of update managed in the bot will include an user, a chat and a message. Since the most common type of
    update handled by the bot, message defaults to False. Otherwise, the update will be a pure message update.

    Args:
        user (bool, optional): Whether to include user information in the update request. Defaults to True.
        chat (bool, optional): Whether to include chat information in the update request. Defaults to True.
        message (bool, optional): Whether to include message information in the update request. Defaults to True.
        callback_data (CallbackData | bool, optional): Defines whether or not the update should include callback data.
            If True, a default CallbackQuery will be added. If a CallbackData object is provided, it will be used to
            generate the CallbackQuery. Defaults to False.
        inline_query (str, optional): The inline query string. Defaults to "".
        chat_join_request (bool, optional): When True the update carries a ChatJoinRequest built from the
            fixture's chat and user. Defaults to False.
        chosen_inline_result (str | None, optional): The id of the inline result the user picked. When set,
            the update carries a ChosenInlineResult for it, sent as ``inline_message_id``. Defaults to None.
        media_group_id (str | None, optional): The album the message belongs to. Telegram sets it on every
            message of a media group. Defaults to None.
        language_code (str | None, optional): When set, overrides the sender's Telegram ``language_code``
            (the IETF BCP-47 client-language tag). Defaults to None, leaving the fixture user's value.
        message_date (dt.datetime, optional): When the message the update carries was sent. Handlers
            that delete the message they were tapped on read it. Defaults to DEFAULT_TEST_DATE.
        tapped_message_id (int, optional): The id of the message a callback query sits on. Defaults to
            DEFAULT_MESSAGE_ID, the id MockApi answers `send_message_to_user` with.
    """

    user: bool = True
    chat: bool = True
    message: bool = True
    message_text: str | None = None
    entities: list[MessageEntity] | None = None
    location: Location | None = None
    photo: tuple[PhotoSize, ...] = ()
    media_group_id: str | None = None
    document: Document | None = None
    callback_query: CallbackData | bool = False
    command: str | bool = False
    command_args: str | None = None
    inline_query: str | InlineQuery = ""
    inline_message_id: str | None = DEFAULT_INLINE_MESSAGE_ID
    chosen_inline_result: str | None = None
    from_bot_chat: bool = True
    chat_join_request: bool = False
    language_code: str | None = None
    rich_message: bool = False
    message_date: dt.datetime = DEFAULT_TEST_DATE
    tapped_message_id: int = DEFAULT_MESSAGE_ID


def create_meetup(
    id: int,
    title: str = "Default title",
    description: str | None = None,
    datetime: dt.datetime | None = None,
    created_time: dt.datetime | None = None,
    activated_time: dt.datetime | None = None,
    expiration_time: dt.datetime | None = None,
    expiration_notification_sent: bool = False,
    warned_time: dt.datetime | None = None,
    location: MeetupLocation | None = None,
    max_members: int | None = None,
    waiting_list: bool = False,
    language: str | None = "en",
    owner: User | None = None,
    public: bool = False,
    invitation: bool = False,
    incognito: bool = False,
    active: bool = True,
) -> Meetup:
    meetup = Meetup(
        id=id,
        title=title,
        description=description,
        datetime=datetime,
        created_time=created_time or dt.datetime.now(dt.UTC),
        activated_time=activated_time or dt.datetime.now(dt.UTC),
        expiration_time=expiration_time,
        expiration_notification_sent=expiration_notification_sent,
        warned_time=warned_time,
        waiting_list=waiting_list,
        public=public,
        language=language,
        location=location or MeetupLocation(),
        max_members=max_members,
        allow_invitation=invitation,
        incognito=incognito,
        active=active,
    )

    if owner:
        meetup.owner = owner
        if owner.id:
            meetup.owner_id = owner.id
        owner.meetups.append(meetup)

    return meetup


def create_settings(
    id: int = 1,
    user: User | None = None,
    language: str = "en",
    timezone: str = "UTC",
    notification: bool = True,
    deletion_warning: bool = True,
    deletion_notice: bool = True,
    timeout: int = 1,
    default_waiting_list: bool = False,
    default_public: bool = False,
    default_allow_invitation: bool = False,
    default_incognito: bool = False,
) -> Settings:
    return Settings(
        id=id,
        language=language,
        timezone=timezone,
        notification=notification,
        deletion_warning=deletion_warning,
        deletion_notice=deletion_notice,
        timeout=timeout,
        default_waiting_list=default_waiting_list,
        default_public=default_public,
        default_allow_invitation=default_allow_invitation,
        default_incognito=default_incognito,
    )


def create_user(
    id: int,
    username: str | None = None,
    tg_user_id: int = 123,
    first_name: str = "Test FirstName",
    last_name: str | None = None,
    status: UserStatus = UserStatus.MEMBER,
    supporter_level: SupporterLevel = SupporterLevel.NONE,
    owned_meetings: list[Meetup] | None = None,
    settings: Settings | None = None,
    left_time: dt.datetime | None = None,
) -> User:
    return User(
        id=id,
        tg_user_id=tg_user_id,
        username=username,
        first_name=first_name,
        last_name=last_name,
        status=status,
        supporter_level=supporter_level,
        left_time=left_time,
        meetups=owned_meetings or [],
        settings=settings or create_settings(),
    )


def create_member(id: int, tg_user_id: int, language: str = "en", status: UserStatus = UserStatus.MEMBER) -> User:
    """A member with its own Settings row whose id is tied to the user id, so building several
    members in one test yields distinct settings instead of colliding on the default id=1."""
    return create_user(id=id, tg_user_id=tg_user_id, status=status, settings=create_settings(id=id, language=language))


def create_joined_link(
    user: User,
    meetup: Meetup,
    id: int | None = None,
    created_time: dt.datetime | None = None,
    is_waiting_list: bool = False,
    notification_sent: bool = False,
    invited_by: User | None = None,
) -> JoinedUsers:
    return JoinedUsers(
        id=id,
        user_id=user.db_id,
        meetup_id=meetup.db_id,
        user=user,
        meetup=meetup,
        created_time=created_time or dt.datetime.now(dt.UTC),
        is_waiting_list=is_waiting_list,
        notification_sent=notification_sent,
        invited_by=invited_by,
    )


def create_supporter_subscription(
    user_id: int,
    patreon_user_id: str,
    support_expiration: dt.datetime | None = None,
    expiration_notified: bool = False,
) -> SupporterSubscription:
    return SupporterSubscription(
        user_id=user_id,
        patreon_user_id=patreon_user_id,
        support_expiration=support_expiration,
        expiration_notified=expiration_notified,
    )


def create_patreon_config(
    client_id: str = "test-client-id",
    client_secret: str = "test-client-secret",
    campaign_id: str = "12345",
    redirect_uri: str = "https://bot.example/patreon/callback",
    state_secret: str | None = None,
    encryption_key: str | None = None,
) -> PatreonConfig:
    """Build a valid PatreonConfig for tests. ``state_secret`` and ``encryption_key`` default to
    freshly generated Fernet keys so OAuth state signing and token encryption work out of the box."""
    return PatreonConfig(
        client_id=client_id,
        client_secret=SecretStr(client_secret),
        campaign_id=campaign_id,
        redirect_uri=redirect_uri,
        creator_access_token=SecretStr("creator-access-seed"),
        creator_refresh_token=SecretStr("creator-refresh-seed"),
        state_secret=SecretStr(state_secret or Fernet.generate_key().decode()),
        encryption_key=SecretStr(encryption_key or Fernet.generate_key().decode()),
    )


def create_patreon_creator_token(
    access_token: str = "creator-access-token",
    refresh_token: str = "creator-refresh-token",
    token_expiration: dt.datetime | None = None,
    seed_fingerprint: str = "seed-fingerprint",
) -> PatreonCreatorToken:
    return PatreonCreatorToken(
        access_token=access_token,
        refresh_token=refresh_token,
        token_expiration=token_expiration or dt.datetime.now(dt.UTC),
        seed_fingerprint=seed_fingerprint,
    )


def create_patreon_webhook(
    patreon_webhook_id: str = "wh-12345",
    uri: str = "https://bot.example/patreon/webhook",
    secret: str = "webhook-signing-secret",
) -> PatreonWebhook:
    return PatreonWebhook(
        patreon_webhook_id=patreon_webhook_id,
        uri=uri,
        secret=secret,
    )


def create_message(
    id: int = 1,
    inline_message_id: str | None = "some_inline_message_id",
    chat_instance: str | None = None,
    meetup_id: int = 1,
    message_id: int | None = None,
    chat_id: int | None = None,
) -> MeetupMessage:
    return MeetupMessage(
        id=id,
        inline_message_id=inline_message_id,
        chat_instance=chat_instance,
        meetup_id=meetup_id,
        message_id=message_id,
        chat_id=chat_id,
    )


def create_broadcast(
    id: int | None = None,
    name: str = "Campaign",
    author_tg_id: int = 999,
    status: BroadcastStatus = BroadcastStatus.DRAFT,
    attempts: int = 0,
    total_recipients: int | None = None,
) -> Broadcast:
    return Broadcast(
        id=id,
        name=name,
        author_tg_id=author_tg_id,
        status=status,
        attempts=attempts,
        total_recipients=total_recipients,
    )


def create_bot_config(admin_tg_ids: list[int]) -> BotConfig:
    return BotConfig(token=SecretStr("test-token"), admin_tg_ids=admin_tg_ids)


def owner_with_meeting(meeting_id: int = 1) -> tuple[User, Meetup]:
    """Build a user owning a single meeting. Returns (user, meeting)."""
    meeting = create_meetup(id=meeting_id, title="Test Meeting")
    user = create_user(id=1, tg_user_id=123, owned_meetings=[meeting], settings=Settings(id=1))
    return user, meeting


def telegram_user_from_user(user: User) -> TgUser:
    return TgUser(
        id=user.tg_user_id,
        first_name=user.first_name,
        last_name=user.last_name,
        username=user.username,
        is_bot=False,
    )


def callback_query_from_callback_data(
    data: CallbackData, user: TgUser, message: Message, inline_message_id: str | None, is_bot_chat: bool
) -> CallbackQuery:
    if is_bot_chat:
        # Bot chats have a message attached to it. Inline messages from outside the bot chat do not
        return CallbackQuery(
            id=str(DEFAULT_MESSAGE_ID), from_user=user, data=str(data), chat_instance="someinstance", message=message
        )
    return CallbackQuery(
        id=str(DEFAULT_MESSAGE_ID),
        from_user=user,
        data=str(data),
        chat_instance="someinstance",
        inline_message_id=inline_message_id,
    )


def callback_message(request: UpdateRequest, tg_message: Message | None, chat: Chat, user: TgUser) -> Message:
    """The message a callback query sits on. A request with the default date and id keeps the fixture
    message."""
    if (
        tg_message is not None
        and request.message_date == DEFAULT_TEST_DATE
        and request.tapped_message_id == DEFAULT_MESSAGE_ID
    ):
        return tg_message
    return Message(request.tapped_message_id, date=request.message_date, chat=chat, from_user=user, text="")


def create_test_app() -> Application:
    builder = ApplicationBuilder()
    # The bot needs to be set but we canont allow it to have defaults or
    # extra configurations will be set for the scheduler. Lets force it to not
    # have any configuration to make sure the schedulers use default values.
    bot = mock.MagicMock(spec=ExtBot)
    bot.defaults = None
    builder.bot(bot)
    builder.context_types(ContextTypes(context=MitupContext, user_data=MitupUserData))
    app = builder.build()
    # Mirror MitupRuntime: stash a BotConfig so `context.bot_config` (used by `guards.is_admin`)
    # always resolves. The default allowlist is empty, so `is_admin` is False unless a test stashes
    # a config naming the acting user as an admin.
    app.bot_data[BOT_CONFIG_KEY] = create_bot_config([])
    return app


def create_update(
    request: UpdateRequest,
    tg_chat: Chat | None = None,
    tg_user: TgUser | None = None,
    tg_message: Message | None = None,
    tg_callback_query: CallbackQuery | None = None,
) -> Update:
    # Use defaults if not provided to make fixture injection easier
    chat = tg_chat or Chat(id=DEFAULT_CHAT_ID, type="private")
    user = tg_user or TgUser(**DEFAULT_TG_USER_PARAMS)

    if request.language_code is not None:
        user = TgUser(
            id=user.id,
            first_name=user.first_name,
            is_bot=user.is_bot,
            last_name=user.last_name,
            username=user.username,
            language_code=request.language_code,
        )

    if request.rich_message:
        # A Bot API rich message has no `text`; its payload lands in the message's `api_kwargs`.
        # Building it through `Update.de_json` populates `api_kwargs` the way a real update would.
        payload = {
            "update_id": DEFAULT_MESSAGE_ID,
            "message": {
                "message_id": DEFAULT_MESSAGE_ID,
                "date": int(request.message_date.timestamp()),
                "chat": chat.to_dict(),
                "from": user.to_dict(),
                "rich_message": {"kind": "rich"},
            },
        }
        rich_update = Update.de_json(payload, None)
        assert rich_update is not None
        return rich_update

    if request.command:
        bot_command = request.command if isinstance(request.command, str) else "test_command"
        text = f"/{bot_command}"
        if request.command_args:
            text = f"{text} {request.command_args}"
        message = Message(
            DEFAULT_MESSAGE_ID,
            date=request.message_date,
            chat=chat,
            from_user=user,
            entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(bot_command) + 1, user=user)],
            text=text,
        )
        return Update(DEFAULT_MESSAGE_ID, message=message)

    if request.callback_query:
        msg = callback_message(request, tg_message, chat, user)

        # If no default callback query provided, create one
        default_cb = tg_callback_query or CallbackQuery(
            id=str(DEFAULT_MESSAGE_ID), from_user=user, message=msg, chat_instance="inst"
        )

        query = (
            callback_query_from_callback_data(
                request.callback_query, user, msg, request.inline_message_id, request.from_bot_chat
            )
            if isinstance(request.callback_query, CallbackData)
            else default_cb
        )
        return Update(DEFAULT_MESSAGE_ID, callback_query=query)
    if request.chat_join_request:
        return Update(
            DEFAULT_MESSAGE_ID,
            chat_join_request=ChatJoinRequest(chat=chat, from_user=user, date=DEFAULT_TEST_DATE, user_chat_id=user.id),
        )
    if request.chosen_inline_result is not None:
        return Update(
            DEFAULT_MESSAGE_ID,
            chosen_inline_result=ChosenInlineResult(
                result_id=request.chosen_inline_result,
                from_user=user,
                query=request.chosen_inline_result,
                inline_message_id=request.inline_message_id,
            ),
        )
    if request.inline_query:
        if isinstance(request.inline_query, InlineQuery):
            return Update(DEFAULT_MESSAGE_ID, inline_query=request.inline_query)

        # If a string is provided for inline_query but no tg_inline_query object, construct one
        query_text = request.inline_query
        return Update(
            DEFAULT_MESSAGE_ID,
            inline_query=InlineQuery(id=str(DEFAULT_MESSAGE_ID), from_user=user, query=query_text, offset=""),
        )
    if not (request.user and request.message and request.chat):
        # Any update that we manage in this bot has an associated user, chat or message:
        # - CallbackQuery
        # - Message
        # - Inlinequery
        # - Location
        # If we want to validate that the update doesn't have an user we need to provide an empty update
        return Update(DEFAULT_MESSAGE_ID)

    # If we have a message we will al ways have a chat and a user
    # We are not dealing yet with types of updates that can have a chat without a message
    return Update(
        DEFAULT_MESSAGE_ID,
        Message(
            DEFAULT_MESSAGE_ID,
            date=request.message_date,
            chat=chat,
            from_user=user,
            text=request.message_text,
            entities=request.entities,
            location=request.location,
            photo=request.photo,
            media_group_id=request.media_group_id,
            document=request.document,
        ),
    )
