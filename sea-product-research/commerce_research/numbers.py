"""Strict numbers; IDs and decimal money must not pass through binary floats."""
from decimal import Decimal, InvalidOperation


def identifier(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    return str(value).strip() or None


def decimal_text(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return format(number, "f") if number.is_finite() and number >= 0 else None


def count(value):
    text = decimal_text(value)
    if text is None:
        return None
    value = Decimal(text)
    return int(value) if value == value.to_integral_value() else None


def mapping(value):
    return value if isinstance(value, dict) else {}
