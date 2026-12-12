from collections.abc import Collection
from dataclasses import dataclass
from typing import Any
from unittest import mock

from telegram import Update

from mitup_bot.api_wrapper import ApiOutbox, OutboxStrategy, TelegramApi
from mitup_bot.models import Meetup, Message, User
from mitup_bot.utils.entities import FormattedText
from mitup_bot.utils.rich_message import RichContent, RichMessagePayload
from mitup_bot.views import InlineResultsButton, MitupInlineView, MitupView
from tests.assertions import assert_awaited_once_with_diff, assert_awaited_with_diff

from .constants import DEFAULT_CURRENT_MESSAGE, DEFAULT_FALSE, DEFAULT_MESSAGE_ID, DEFAULT_NONE, DefaultValue

# Sentinel marking a register_on_method argument as omitted, so a canned ``None`` return value or a
# ``None`` side effect (which clears a previously registered one) can still be distinguished from "leave
# the mock untouched".
UNSET: Any = object()


def applied(result: object) -> bool:
    """Read a membership op's answer as the bool the real wrapper returns.

    The ops report whether Telegram applied the change. Unstubbed they answer with a bare mock,
    which stands for the ordinary success, so a test only registers a value to exercise the refusal
    — and the mock stays uncreated until called, which is what `assert_method_just_called(times=0)`
    reads.
    """
    return result is not False


@dataclass
class MockApi(TelegramApi):
    """
    Drop-in replacement for the TelegramApi class used for testing. It overrides all methods with mocks
    and provides helper methods to assert whenter the different api methods were called or not.
    """

    def __init__(self):
        self.mock_mapping: dict[str, mock.AsyncMock] = {}
        # Predicate membership/admin ops default to False so tests opt in explicitly; a bare AsyncMock
        # return would be truthy and silently flip the ban/label decisions that read them.
        self.register_on_method("is_chat_member", return_value=False)
        self.register_on_method("is_chat_admin", return_value=False)
        self.register_on_method("is_chat_banned", return_value=False)

    def begin_capture(self) -> ApiOutbox:
        """MockApi is transparent to write-mode capture: the decorator gets an outbox that
        stays empty, so mocked calls record at call time exactly as under plain handlers and
        the hundreds of existing assertions keep their semantics. Tests that need to observe
        real enqueue/drain ordering should exercise a real TelegramApi instead."""
        return ApiOutbox()

    def send_message_to_user(self, user: User, view: MitupView | RichContent | str):
        # Answered with the message the default update fixtures tap, so a flow that only acts on its
        # latest screen recognises it.
        self.mock_mapping.setdefault(
            "send_message_to_user",
            mock.AsyncMock(name="send_message_to_user", return_value=mock.Mock(message_id=DEFAULT_MESSAGE_ID)),
        )
        return self.call_mock("send_message_to_user", user=user, view=view)

    def send_message_to_chat(self, chat_id: int, view: MitupView | RichContent | str):
        return self.call_mock("send_message_to_chat", chat_id=chat_id, view=view)

    def send_message(
        self,
        update: Update,
        view: MitupView | RichContent | str,
        *,
        strategy: OutboxStrategy | None = None,
    ):
        # A missing strategy is recorded as an absent argument, so the assertions of the callers
        # that never pass one keep naming the two arguments they care about.
        return self.call_mock(
            "send_message", update=update, view=view, strategy=DEFAULT_NONE if strategy is None else strategy
        )

    def send_rich_payload(self, chat_id: int, message: RichMessagePayload):
        return self.call_mock("send_rich_payload", chat_id=chat_id, message=message)

    def send_draft(self, update: Update, view: MitupView | RichContent | str, *, draft_id: int):
        return self.call_mock("send_draft", update=update, view=view, draft_id=draft_id)

    def edit_message(self, update: Update, view: MitupView | RichContent | str):
        return self.call_mock("edit_message", update=update, view=view)

    def delete_message(self, update: Update):
        return self.call_mock("delete_message", update=update)

    def edit_message_for_user(self, user: User, message_id: int, view: MitupView | RichContent | str):
        return self.call_mock("edit_message_for_user", user=user, message_id=message_id, view=view)

    def update_single_meeting_message(
        self,
        message: Message,
        meeting: Meetup,
        was_deleted: bool = DEFAULT_FALSE,  # type: ignore
        has_finished: bool = DEFAULT_FALSE,  # type: ignore
    ):
        return self.call_mock(
            "update_single_meeting_message",
            message=message,
            meeting=meeting,
            was_deleted=was_deleted,
            has_finished=has_finished,
        )

    def update_meeting_messages(
        self,
        *,
        meeting: Meetup,
        current_message: Message | None = DEFAULT_NONE,  # type: ignore
        skip_current: bool = DEFAULT_FALSE,  # type: ignore
        was_deleted: bool = DEFAULT_FALSE,  # type: ignore
        has_finished: bool = DEFAULT_FALSE,  # type: ignore
        only_message_db_ids: Collection[int] | None = DEFAULT_NONE,  # type: ignore
        strategy: OutboxStrategy | None = None,
    ):
        return self.call_mock(
            "update_meeting_messages",
            meeting=meeting,
            current_message=current_message,
            skip_current=skip_current,
            was_deleted=was_deleted,
            has_finished=has_finished,
            only_message_db_ids=only_message_db_ids,
            strategy=DEFAULT_NONE if strategy is None else strategy,
        )

    def answer_callback_query(
        self,
        update: Update,
        text: str | FormattedText | None = DEFAULT_NONE,  # type: ignore
        show_alert: bool = DEFAULT_FALSE,  # type: ignore
        *,
        url: str | None = DEFAULT_NONE,  # type: ignore
    ):
        return self.call_mock("answer_callback_query", update=update, text=text, show_alert=show_alert, url=url)

    def close_callback_query(self, update: Update):
        return self.call_mock("close_callback_query", update=update)

    def answer_inline_query(
        self,
        update: Update,
        results: list[MitupInlineView],
        button: InlineResultsButton | None = DEFAULT_NONE,  # type: ignore
        cache_time: int = DEFAULT_NONE,  # type: ignore
    ):
        return self.call_mock(
            "answer_inline_query", update=update, results=results, button=button, cache_time=cache_time
        )

    async def leave_chat(self, chat_id: int) -> bool:
        return applied(await self.call_mock("leave_chat", chat_id=chat_id))

    async def approve_chat_join_request(self, chat_id: int, tg_user_id: int) -> bool:
        return applied(await self.call_mock("approve_chat_join_request", chat_id=chat_id, tg_user_id=tg_user_id))

    async def decline_chat_join_request(self, chat_id: int, tg_user_id: int) -> bool:
        return applied(await self.call_mock("decline_chat_join_request", chat_id=chat_id, tg_user_id=tg_user_id))

    async def ban_chat_member(self, chat_id: int, tg_user_id: int) -> bool:
        return applied(await self.call_mock("ban_chat_member", chat_id=chat_id, tg_user_id=tg_user_id))

    async def unban_chat_member(self, chat_id: int, tg_user_id: int, only_if_banned: bool = True) -> bool:
        return applied(
            await self.call_mock(
                "unban_chat_member", chat_id=chat_id, tg_user_id=tg_user_id, only_if_banned=only_if_banned
            )
        )

    def is_chat_member(self, chat_id: int, tg_user_id: int):
        return self.call_mock("is_chat_member", chat_id=chat_id, tg_user_id=tg_user_id)

    def is_chat_admin(self, chat_id: int, tg_user_id: int):
        return self.call_mock("is_chat_admin", chat_id=chat_id, tg_user_id=tg_user_id)

    def is_chat_banned(self, chat_id: int, tg_user_id: int):
        return self.call_mock("is_chat_banned", chat_id=chat_id, tg_user_id=tg_user_id)

    def register_on_method(self, name: str, *, return_value: Any = UNSET, side_effect: Any = UNSET) -> mock.AsyncMock:
        """Register a canned return value and/or side effect on a mocked api method, so a test can
        control what it answers or observe the moment it is called without monkeypatching the class.
        Returns the underlying mock so the caller can assert on it."""
        mocked = self.mock_method(name)
        if return_value is not UNSET:
            mocked.return_value = return_value
        if side_effect is not UNSET:
            mocked.side_effect = side_effect
        return mocked

    def call_mock(self, name: str, **kwargs: DefaultValue | Any) -> mock.AsyncMock:
        new_kwargs = {arg: value for arg, value in kwargs.items() if not isinstance(value, DefaultValue)}
        return self.mock_method(name)(**new_kwargs)

    def mock_method(self, name: str) -> mock.AsyncMock:
        return self.mock_mapping.setdefault(name, mock.AsyncMock(name=name))

    def call_args_list(self, name: str) -> mock._CallList:
        return self.mock_method(name).call_args_list

    def call_args(self, name: str) -> mock._Call:
        return self.mock_method(name).call_args

    def assert_method_just_called(self, name: str, times: int = 1):
        """Asserts that a given method has been called, no matter the arguments"""
        mocked_method = self.mock_mapping.get(name)
        if times == 0:
            assert mocked_method is None
        else:
            assert mocked_method is not None
            assert mocked_method.call_count == times

    def assert_send_message_called(
        self,
        update: Update,
        view: MitupView | RichContent | str,
        times: int = 1,
        strategy: OutboxStrategy | None = None,
    ):
        self.assert_method_called("send_message", update=update, view=view, times=times, strategy=strategy)

    def assert_send_message_to_user_called(self, user: User, view: MitupView | RichContent | str, times: int = 1):
        if times == 1:
            assert_awaited_once_with_diff(self.mock_method("send_message_to_user"), user=user, view=view)
        else:
            assert_awaited_with_diff(self.mock_method("send_message_to_user"), times, user=user, view=view)

    def assert_send_message_to_chat_called(self, chat_id: int, view: MitupView | RichContent | str, times: int = 1):
        if times == 1:
            assert_awaited_once_with_diff(self.mock_method("send_message_to_chat"), chat_id=chat_id, view=view)
        else:
            assert_awaited_with_diff(self.mock_method("send_message_to_chat"), times, chat_id=chat_id, view=view)

    def assert_edit_message_called(self, update: Update, view: MitupView | RichContent | str, times: int = 1):
        self.assert_method_called("edit_message", update=update, view=view, times=times)

    def assert_edit_message_for_user_called(
        self, user: User, message_id: int, view: MitupView | RichContent | str, times: int = 1
    ):
        if times == 1:
            assert_awaited_once_with_diff(
                self.mock_method("edit_message_for_user"), user=user, message_id=message_id, view=view
            )
        else:
            assert_awaited_with_diff(
                self.mock_method("edit_message_for_user"), times, user=user, message_id=message_id, view=view
            )

    def assert_answer_callback_query_called(
        self,
        update: Update,
        text: str | FormattedText | None = None,
        show_alert: bool = False,
        times: int = 1,
    ):
        if times == 1:
            assert_awaited_once_with_diff(
                self.mock_method("answer_callback_query"), update=update, text=text, show_alert=show_alert
            )
        else:
            assert_awaited_with_diff(
                self.mock_method("answer_callback_query"), times, update=update, text=text, show_alert=show_alert
            )

    def assert_close_callback_query_called(self, update: Update):
        assert_awaited_once_with_diff(self.mock_method("close_callback_query"), update=update)

    def assert_answer_inline_query_called(
        self,
        update: Update,
        results: list[MitupInlineView],
        button: object | None = None,
        cache_time: int | None = None,
        times: int = 1,
    ):
        kwargs: dict[str, object] = {"update": update, "results": results}
        if button is not None:
            kwargs["button"] = button
        if cache_time is not None:
            kwargs["cache_time"] = cache_time
        if times == 1:
            assert_awaited_once_with_diff(self.mock_method("answer_inline_query"), **kwargs)
        else:
            assert_awaited_with_diff(self.mock_method("answer_inline_query"), times, **kwargs)

    def assert_update_single_meeting_message_called(
        self,
        message: Message,
        meeting: Meetup,
        was_deleted: bool | None = None,
        has_finished: bool | None = None,
        times: int = 1,
    ):
        arguments: dict[str, Any] = {
            "message": message,
            "meeting": meeting,
        }
        if was_deleted is not None:
            arguments["was_deleted"] = was_deleted
        if has_finished is not None:
            arguments["has_finished"] = has_finished

        if times == 1:
            assert_awaited_once_with_diff(self.mock_method("update_single_meeting_message"), **arguments)
        else:
            assert_awaited_with_diff(self.mock_method("update_single_meeting_message"), times, **arguments)

    def assert_update_single_meeting_message_not_called(self):
        self.assert_method_just_called("update_single_meeting_message", times=0)

    def assert_update_meeting_messages_called(
        self,
        meeting: Meetup,
        current_message: Message | None = DEFAULT_CURRENT_MESSAGE,
        skip_current: bool | None = None,
        was_deleted: bool | None = None,
        only_message_db_ids: Collection[int] | None = None,
        strategy: OutboxStrategy | None = None,
        times: int = 1,
    ):
        arguments: dict[str, Any] = {
            "meeting": meeting,
        }
        if strategy is not None:
            arguments["strategy"] = strategy
        if current_message != DEFAULT_CURRENT_MESSAGE:
            arguments["current_message"] = current_message
        if skip_current is not None:
            arguments["skip_current"] = skip_current
        if was_deleted is not None:
            arguments["was_deleted"] = was_deleted
        if only_message_db_ids is not None:
            arguments["only_message_db_ids"] = only_message_db_ids

        if times == 1:
            assert_awaited_once_with_diff(self.mock_method("update_meeting_messages"), **arguments)
        else:
            assert_awaited_with_diff(self.mock_method("update_meeting_messages"), times, **arguments)

    def assert_update_meeting_messages_not_called(self):
        self.assert_method_just_called("update_meeting_messages", times=0)

    def assert_send_message_not_called(self):
        self.mock_method("send_message").assert_not_called()

    def assert_edit_message_not_called(self):
        self.mock_method("edit_message").assert_not_called()

    def assert_delete_message_called(self, update: Update, times: int = 1):
        if times == 1:
            assert_awaited_once_with_diff(self.mock_method("delete_message"), update=update)
        else:
            assert_awaited_with_diff(self.mock_method("delete_message"), times, update=update)

    def assert_delete_message_not_called(self):
        self.mock_method("delete_message").assert_not_called()

    def assert_method_called(
        self,
        method_name: str,
        update: Update,
        view: MitupView | RichContent | str,
        times: int,
        strategy: OutboxStrategy | None = None,
    ):
        # Validate that the update has been properly generated.
        # Bot-chat updates have effective_chat + effective_message.
        # Inline message updates have callback_query.inline_message_id instead.
        is_bot_chat = update.effective_chat is not None and update.effective_message is not None
        is_inline = update.callback_query is not None and update.callback_query.inline_message_id is not None
        assert is_bot_chat or is_inline, (
            "Update must have either (effective_chat + effective_message) or "
            "(callback_query.inline_message_id) to call API methods"
        )

        arguments: dict[str, Any] = {"update": update, "view": view}
        if strategy is not None:
            arguments["strategy"] = strategy
        if times == 1:
            assert_awaited_once_with_diff(self.mock_method(method_name), **arguments)
        else:
            assert_awaited_with_diff(self.mock_method(method_name), times, **arguments)
