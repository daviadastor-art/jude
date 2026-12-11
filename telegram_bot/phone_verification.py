"""Helpers for optionally validating a Telegram contact shared by the user."""
from __future__ import annotations

import re


def normalize_contact_phone(phone_number: str | None) -> str | None:
    """Normalize harmless spacing while rejecting empty or malformed contact values."""
    value = str(phone_number or "").strip()
    if not value or len(value) > 32 or not re.fullmatch(r"\+?[0-9() .-]+", value):
        return None
    digits = re.sub(r"\D", "", value)
    if not 7 <= len(digits) <= 20:
        return None
    return value


def is_own_contact(contact, telegram_user_id) -> bool:
    """Only accept a Telegram contact explicitly tied to the sender's user ID."""
    try:
        return bool(
            contact
            and contact.user_id is not None
            and int(contact.user_id) == int(telegram_user_id)
            and normalize_contact_phone(contact.phone_number)
        )
    except (TypeError, ValueError, AttributeError):
        return False
