import datetime as dt

import pytest
from pydantic import SecretStr

from mitup_bot.acquisition import INVITE_KIND
from mitup_bot.invite_link import (
    INVITE_LINK_LIFETIME,
    InviteLinkRefusal,
    mint_invite_payload,
    verify_invite_token,
)

SECRET = SecretStr("123456:test-bot-token")
TAPPER_TG_ID = 123
MEETING_ID = 16024
NOW = dt.datetime(2026, 12, 3, 21, 46, tzinfo=dt.UTC)


def token_of(payload: str) -> str:
    kind, _, token = payload.partition("_")
    assert kind == INVITE_KIND
    return token


def test_a_minted_link_opens_the_meeting_for_the_tapper():
    payload = mint_invite_payload(SECRET, TAPPER_TG_ID, MEETING_ID, NOW)

    assert verify_invite_token(SECRET, TAPPER_TG_ID, token_of(payload), NOW) == MEETING_ID


def test_a_minted_payload_fits_the_telegram_start_parameter():
    largest_meeting_id = 9_223_372_036_854_775_807

    payload = mint_invite_payload(SECRET, TAPPER_TG_ID, largest_meeting_id, NOW)

    assert len(payload) <= 64
    assert payload.replace("_", "").replace("-", "").isalnum()
    assert payload.isascii()


def test_the_link_expires_after_its_lifetime():
    token = token_of(mint_invite_payload(SECRET, TAPPER_TG_ID, MEETING_ID, NOW))

    just_before = NOW + INVITE_LINK_LIFETIME - dt.timedelta(seconds=1)
    assert verify_invite_token(SECRET, TAPPER_TG_ID, token, just_before) == MEETING_ID
    assert verify_invite_token(SECRET, TAPPER_TG_ID, token, NOW + INVITE_LINK_LIFETIME) is InviteLinkRefusal.EXPIRED


def test_a_link_forwarded_to_someone_else_opens_nothing():
    token = token_of(mint_invite_payload(SECRET, TAPPER_TG_ID, MEETING_ID, NOW))

    assert verify_invite_token(SECRET, TAPPER_TG_ID + 1, token, NOW) is InviteLinkRefusal.SIGNATURE_MISMATCH


def test_a_link_signed_with_another_bot_token_opens_nothing():
    token = token_of(mint_invite_payload(SecretStr("654321:another-bot-token"), TAPPER_TG_ID, MEETING_ID, NOW))

    assert verify_invite_token(SECRET, TAPPER_TG_ID, token, NOW) is InviteLinkRefusal.SIGNATURE_MISMATCH


@pytest.mark.parametrize("part", [0, 1, 2], ids=["meeting_id", "expiry", "mac"])
def test_a_tampered_link_opens_nothing(part: int):
    meeting_part, expiry_part, mac = token_of(mint_invite_payload(SECRET, TAPPER_TG_ID, MEETING_ID, NOW)).split("_", 2)
    parts = [meeting_part, expiry_part, mac]
    parts[part] = str(int(parts[part]) + 1) if part < 2 else ("A" if mac[0] != "A" else "B") + mac[1:]

    assert verify_invite_token(SECRET, TAPPER_TG_ID, "_".join(parts), NOW) is InviteLinkRefusal.SIGNATURE_MISMATCH


@pytest.mark.parametrize(
    "token",
    [None, str(MEETING_ID), f"{MEETING_ID}_1765300000", f"{MEETING_ID}_1765300000_short", "٣_1_" + "A" * 22],
    ids=["no_token", "meeting_id_only", "no_mac", "short_mac", "non_ascii_digits"],
)
def test_a_crafted_token_is_malformed(token: str | None):
    assert verify_invite_token(SECRET, TAPPER_TG_ID, token, NOW) is InviteLinkRefusal.MALFORMED
