"""Finding Solar Hijri (Jalali) and Gregorian dates in Persian and English text."""

import re

from .normalize import normalize, to_ascii_digits

JALALI_MONTHS = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
                 "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]
GREGORIAN_MONTHS = ["january", "february", "march", "april", "may", "june", "july",
                    "august", "september", "october", "november", "december"]
GREGORIAN_MONTHS_FA = ["ژانویه", "فوریه", "مارس", "آوریل", "مه", "ژوئن", "ژوئیه",
                       "اوت", "سپتامبر", "اکتبر", "نوامبر", "دسامبر"]


def _month_index(token, names):
    token = normalize(token)
    for i, name in enumerate(names):
        if normalize(name) == token:
            return i + 1
    return None


def parse_jalali(text):
    """Return the last (y, m, d) Jalali date found in text, or None.

    Accepts ``1403/01/06``, ``1403-1-6`` and ``۶ فروردین ۱۴۰۳`` (numeric day only).
    """
    return _parse(text, JALALI_MONTHS)


def parse_gregorian(text):
    """Return the last (y, m, d) Gregorian date found in text, or None.

    Accepts ``2025-03-21``, ``21 March 2025``, ``March 21, 2025`` and ``۲۱ مارس ۲۰۲۵``.
    """
    found = _parse(text, GREGORIAN_MONTHS)
    fa = _parse(text, GREGORIAN_MONTHS_FA)
    return found or fa


def _parse(text, names):
    t = to_ascii_digits(normalize(text))
    candidates = []
    for m in re.finditer(r"(\d{3,4})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{1,2})", to_ascii_digits(text)):
        candidates.append((m.start(), (int(m.group(1)), int(m.group(2)), int(m.group(3)))))
    month_alt = "|".join(re.escape(normalize(n)) for n in names)
    for m in re.finditer(r"(\d{1,2})(?:st|nd|rd|th|م|ام)?\s+(" + month_alt + r")\s+(?:سال\s+|ماه\s+)?(\d{3,4})", t):
        candidates.append((m.start(), (int(m.group(3)), _month_index(m.group(2), names), int(m.group(1)))))
    for m in re.finditer(r"(" + month_alt + r")\s+(\d{1,2})(?:st|nd|rd|th)?\s+(\d{3,4})", t):
        candidates.append((m.start(), (int(m.group(3)), _month_index(m.group(1), names), int(m.group(2)))))
    if not candidates:
        return None
    return max(candidates)[1]


def parse_date_spec(spec):
    """Parse a gold date written as ``YYYY-MM-DD``."""
    y, m, d = (int(x) for x in to_ascii_digits(spec).split("-"))
    return y, m, d
