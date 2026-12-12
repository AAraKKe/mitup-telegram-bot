from enum import Enum, auto

from mitup_bot.handler_id import HandlerId

# Ahead of the onboarding conversation (-1), the first flow a `/start` can disturb.
INVITE_LINK_CHECK_GROUP = -2


class MeetingHandlerId(HandlerId):
    CREATE_MEETING_CALLBACK = auto()
    CREATE_MEETING_CONVERSATION = auto()
    CREATE_MEETING_TITLE_MESSAGE = auto()
    CREATE_MEETING_CANCEL_CALLBACK = auto()
    CREATE_MEETING_INVALID_TITLE_MESSAGE = auto()
    CREATE_MEETING_RICH_MESSAGE = auto()
    SHOW_MEETING_CALLBACK = auto()
    DELETE_MEETING_CALLBACK = auto()
    CONFIRM_DELETE_MEETING_CALLBACK = auto()
    DECLINE_DELETE_MEETING_CALLBACK = auto()

    # Past meeting handlers
    SHOW_PAST_MEETING_CALLBACK = auto()
    REACTIVATE_MEETING_CALLBACK = auto()
    DELETE_PAST_MEETING_CALLBACK = auto()
    CONFIRM_DELETE_PAST_MEETING_CALLBACK = auto()
    DECLINE_DELETE_PAST_MEETING_CALLBACK = auto()

    # Join and leave actions
    JOIN = auto()
    LEAVE = auto()

    # Redraw the card in place
    REFRESH = auto()

    # Attach to chat
    ATTACH_TO_CHAT = auto()

    # Invite users
    INVITE_USERS_CALLBACK = auto()
    INVITE_USERS_LINK_CHECK = auto()
    INVITE_USERS_START_LINK = auto()
    INVITE_USERS_CONVERSATION = auto()
    INVITE_USERS_NAME_MESSAGE = auto()
    INVITE_USERS_INVALID_NAME_MESSAGE = auto()
    INVITE_USERS_CONFIRM_CALLBACK = auto()
    INVITE_USERS_DECLINE_CALLBACK = auto()
    INVITE_USERS_CANCEL_CALLBACK = auto()


class ConversationMeetingState(Enum):
    TITLE = auto()


class ConversationInviteState(Enum):
    NAME = auto()
    CONFIRMATION = auto()
