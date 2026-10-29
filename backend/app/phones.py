"""Phone numbers as E.164 (+<country><number>). Indian mobile numbers: +91 then 10 digits
starting 6–9. Never log the result — phone numbers are personal data."""

import re

_E164 = re.compile(r"\+[1-9]\d{7,14}")
_INDIAN_MOBILE = re.compile(r"\+91[6-9]\d{9}")


def normalize_phone(raw: str) -> str:
    """For numbers typed by people: accepts +91 98765 43210, 91 98765 43210, 098765 43210,
    9876543210."""
    value = re.sub(r"[\s\-().]", "", raw.strip())
    if value.startswith("00"):
        value = "+" + value[2:]
    elif re.fullmatch(r"0?[6-9]\d{9}", value):
        value = "+91" + value[-10:]
    elif re.fullmatch(r"91[6-9]\d{9}", value):
        value = "+" + value
    if not _E164.fullmatch(value):
        raise ValueError("not a valid phone number")
    if value.startswith("+91") and not _INDIAN_MOBILE.fullmatch(value):
        raise ValueError("not a valid Indian mobile number")
    return value


def from_whatsapp_id(wa_id: str) -> str:
    """WhatsApp webhooks give the sender as digits with country code and no '+'."""
    if not wa_id.isdigit():
        raise ValueError("WhatsApp id must be digits only")
    return normalize_phone("+" + wa_id)
