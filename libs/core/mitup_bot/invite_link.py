"""The signed `/start` payload that opens the invite flow in the bot's chat.

It is minted only after a tap on a shared card was authorized for that meeting, and it is bound to
the Telegram user who tapped: the user id is signed but not carried, so a forwarded link verifies
for nobody else. The signing key is derived from the bot token, so rotating the token expires the
links already handed out.
"""

import base64
import datetime as dt
import hashlib
import hmac
import re
from enum import StrEnum, auto

from pydantic import SecretStr

from mitup_bot.acquisition import INVITE_KIND

INVITE_LINK_LIFETIME = dt.timedelta(minutes=30)
# Keeps the bot token itself from ever being the MAC key and this key from colliding with other uses.
SIGNING_KEY_LABEL = b"mitup invite link v1"
MAC_BYTES = 16
# The token after the `invite_` kind: meeting id, expiry in unix seconds, and the unpadded base64url MAC.
INVITE_TOKEN_RE = re.compile(r"(\d+)_(\d+)_([A-Za-z0-9_-]{22})", re.ASCII)


class InviteLinkRefusal(StrEnum):
    MALFORMED = auto()
    # A tampered link and a link minted for another Telegram user fail the same check.
    SIGNATURE_MISMATCH = auto()
    EXPIRED = auto()


def invite_link_mac(bot_token: SecretStr, tg_user_id: int, meeting_id: int, expires_at: int) -> str:
    signing_key = hmac.new(bot_token.get_secret_value().encode(), SIGNING_KEY_LABEL, hashlib.sha256).digest()
    message = f"{INVITE_KIND}:{tg_user_id}:{meeting_id}:{expires_at}".encode()
    digest = hmac.new(signing_key, message, hashlib.sha256).digest()[:MAC_BYTES]
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def mint_invite_payload(bot_token: SecretStr, tg_user_id: int, meeting_id: int, now: dt.datetime) -> str:
    expires_at = int((now + INVITE_LINK_LIFETIME).timestamp())
    return f"{INVITE_KIND}_{meeting_id}_{expires_at}_{invite_link_mac(bot_token, tg_user_id, meeting_id, expires_at)}"


def verify_invite_token(
    bot_token: SecretStr, tg_user_id: int, token: str | None, now: dt.datetime
) -> int | InviteLinkRefusal:
    """The meeting id *token* lets *tg_user_id* invite guests to, or why it lets them do nothing.

    *token* is the part of the payload after the `invite_` kind.
    """
    if token is None or (match := INVITE_TOKEN_RE.fullmatch(token)) is None:
        return InviteLinkRefusal.MALFORMED
    meeting_id, expires_at, mac = int(match[1]), int(match[2]), match[3]
    if not hmac.compare_digest(mac, invite_link_mac(bot_token, tg_user_id, meeting_id, expires_at)):
        return InviteLinkRefusal.SIGNATURE_MISMATCH
    if now.timestamp() >= expires_at:
        return InviteLinkRefusal.EXPIRED
    return meeting_id
