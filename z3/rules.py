"""Shared rules from section 4 of the assignment.

Used by the MongoDB import, the operations and the SQL checks, so all of them agree on:
text normalization, IDs, dates, money and cursors.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal


class InvalidInput(ValueError):
    """Invalid request input. Operations return it as an error."""


def text_input(value, name: str) -> str | None:
    """An optional exact-match filter (dataset, currency, ...): None or text, compared as written."""
    if value is not None and not isinstance(value, str):
        raise InvalidInput(f"{name} must be text")
    return value


# --- Text normalization -------------------------------------------------------------------------

UNICODE_VERSION = unicodedata.unidata_version  # 15.1.0 with Python 3.13
VALUE_TYPES = ("person", "organization", "location", "email_address", "phone_number")

# Characters with the Unicode White_Space property.
_WHITESPACE = re.compile("[\t\n\v\f\r \x85\xa0  -     　]+")


def normalize_text(raw: str | None) -> str | None:
    """Remove U+0000, NFKC, collapse whitespace to one space, casefold. Empty result: None."""
    if raw is None:
        return None
    text = unicodedata.normalize("NFKC", raw.replace("\x00", ""))
    text = _WHITESPACE.sub(" ", text).strip(" ")
    return text.casefold() or None


def normalize_value_type(raw: str | None) -> str | None:
    """Trimmed, lowercased entity type; None if it is not a supported value type."""
    value_type = raw.strip().lower() if raw else None
    return value_type if value_type in VALUE_TYPES else None


# --- IDs ----------------------------------------------------------------------------------------
# A source object's logical ID is "<namespace>:<source id>", e.g. "document:1234". The source ID is
# a 64-bit integer (BSON Int64) and leaves the system only as text, never as a JavaScript Number.


def make_id(namespace: str, source_id: int) -> str:
    return f"{namespace}:{source_id}"


def parse_id(text: object, namespace: str) -> int:
    """Source ID from "<namespace>:<id>"; InvalidInput for anything else."""
    match = isinstance(text, str) and re.fullmatch(rf"{namespace}:(0|-?[1-9][0-9]{{0,18}})", text)
    if not match or not -2**63 <= int(match[1]) < 2**63:
        raise InvalidInput(f"Invalid {namespace} ID: {text!r}")
    return int(match[1])


def value_id(value_type: str, text: str) -> str:
    """Deterministic ID of an extracted value: 80 bits of SHA-256 over (type, normalized text)."""
    digest = hashlib.sha256(f"{value_type}\x00{text}".encode()).hexdigest()
    return "value:" + digest[:20]


def assign_value_ids(pairs) -> dict[tuple[str, str], str]:
    """Value ID for every distinct (type, text) pair of the snapshot, with collision handling.

    If two pairs ever get the same hash, the pairs are sorted by their UTF-8 bytes; the first keeps
    the ID and the others get "~2", "~3", ... appended.
    """
    by_id: dict[str, list] = {}
    for pair in set(pairs):
        by_id.setdefault(value_id(*pair), []).append(pair)
    ids = {}
    for base, group in by_id.items():
        group.sort(key=lambda pair: (pair[0].encode(), pair[1].encode()))
        for rank, pair in enumerate(group, start=1):
            ids[pair] = base if rank == 1 else f"{base}~{rank}"
    return ids


def parse_value_id(text: object) -> str:
    if not isinstance(text, str) or not re.fullmatch(r"value:[0-9a-f]{20}(~[0-9]+)?", text):
        raise InvalidInput(f"Invalid value ID: {text!r}")
    return text


# --- Dates --------------------------------------------------------------------------------------
# A usable date is an exact day from 1900-01-01 to 2026-12-31. Every date keeps its raw text and
# gets one status: usable, missing, imprecise, unparsable or out_of_window.
#
# Rules (the Z1 parser, extended; a missing day is never guessed):
#   Z1 forms:  "2005" -> imprecise year, "2005-07" -> imprecise month, "2005-07-04" -> day,
#              "2005-07-04T10:00:00[+02:00]" -> the day as written.
#   Added:     "7/4/2005", "7-4-05" (US month/day/year), "2005/7/4", "July 4, 2005",
#              "4 July 2005"; an optional time after the date is ignored; an optional weekday
#              before it ("Mon", "Monday,") must match the day. "July 2005" -> imprecise month.
#              "A - B", "A to B", "A through B" with two dates -> imprecise range.
#   Two-digit years: 00-26 -> 2000-2026, 27-99 -> 1927-1999.
#   Anything else, an impossible day (2/30/2005, 13/1/2005) or a wrong weekday -> unparsable.
#   A day outside the window -> out_of_window.

WINDOW_START, WINDOW_END = date(1900, 1, 1), date(2026, 12, 31)

MONTHS = {"january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6, "july": 7,
          "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
          "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9,
          "sept": 9, "oct": 10, "nov": 11, "dec": 12}
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))
_TIME = r"(?:,? (?:at )?\d{1,2}:\d{2}(?::\d{2})?(?: ?[ap]\.?m\.?)?(?: [+-]\d{4})?)?"
_DAY_FORMATS = [re.compile(pattern + _TIME, re.ASCII) for pattern in (
    r"(?P<m>\d{1,2})(?P<sep>[/-])(?P<d>\d{1,2})(?P=sep)(?P<y>\d{4}|\d{2})",   # 7/4/2005, 7-4-05
    r"(?P<y>\d{4})/(?P<m>\d{1,2})/(?P<d>\d{1,2})",                            # 2005/7/4
    rf"(?P<mon>{_MONTH})\.? (?P<d>\d{{1,2}})(?:st|nd|rd|th)?,? (?P<y>\d{{4}})",  # July 4, 2005
    rf"(?P<d>\d{{1,2}}) (?P<mon>{_MONTH})\.?,? (?P<y>\d{{4}})",                 # 4 July 2005
)]
_WEEKDAY = re.compile(r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday"
                      r"|mon|tues|tue|wed|thurs|thur|thu|fri|sat|sun)\.?,? (.+)")
_MONTH_YEAR = re.compile(rf"({_MONTH})\.?,? (\d{{4}})", re.ASCII)
_ISO = re.compile(r"\d{4}-\d{2}-\d{2}(?:[ t]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:z|[+-]\d{2}:\d{2})?)?", re.ASCII)
_RANGE = re.compile(r" (?:-|–|—|to|through|thru|until) ")


@dataclass(frozen=True)
class ParsedDate:
    raw: str | None
    status: str                    # usable | missing | imprecise | unparsable | out_of_window
    precision: str | None = None   # day | month | year | range
    day: date | None = None        # the exact day, when the text names one

    @property
    def usable_day(self) -> date | None:
        return self.day if self.status == "usable" else None


def parse_date(raw: str | None) -> ParsedDate:
    if raw is None or not raw.strip():
        return ParsedDate(raw, "missing")
    text = " ".join(raw.split()).lower()
    return _parse_one(raw, text) or _parse_range(raw, text) or ParsedDate(raw, "unparsable")


def _parse_one(raw: str, text: str) -> ParsedDate | None:
    """A single date, or None if no rule recognizes the text."""
    if re.fullmatch(r"\d{4}", text, re.ASCII):
        return ParsedDate(raw, "imprecise", "year") if int(text) >= 1 else ParsedDate(raw, "unparsable")
    if re.fullmatch(r"\d{4}-\d{2}", text, re.ASCII):
        ok = int(text[:4]) >= 1 and 1 <= int(text[5:]) <= 12
        return ParsedDate(raw, "imprecise", "month") if ok else ParsedDate(raw, "unparsable")
    if _ISO.fullmatch(text):
        try:  # validates the day, the time and the offset like Z1
            day = datetime.fromisoformat(text.upper().replace("Z", "+00:00")).date()
        except ValueError:
            return ParsedDate(raw, "unparsable")
        return _exact_day(raw, day.year, day.month, day.day)

    weekday = None
    if match := _WEEKDAY.fullmatch(text):
        weekday, text = WEEKDAYS.index(match[1][:3]), match[2]
    for pattern in _DAY_FORMATS:
        if match := pattern.fullmatch(text):
            parts = match.groupdict()
            month = MONTHS[parts["mon"]] if parts.get("mon") else int(parts["m"])
            year = int(parts["y"])
            if len(parts["y"]) == 2:
                year += 2000 if year <= 26 else 1900
            return _exact_day(raw, year, month, int(parts["d"]), weekday)
    if weekday is None and _MONTH_YEAR.fullmatch(text):
        return ParsedDate(raw, "imprecise", "month")
    return None


def _exact_day(raw: str, year: int, month: int, day: int, weekday: int | None = None) -> ParsedDate:
    try:
        value = date(year, month, day)
    except ValueError:
        return ParsedDate(raw, "unparsable")
    if weekday is not None and value.weekday() != weekday:
        return ParsedDate(raw, "unparsable")
    status = "usable" if WINDOW_START <= value <= WINDOW_END else "out_of_window"
    return ParsedDate(raw, status, "day", value)


def _parse_range(raw: str, text: str) -> ParsedDate | None:
    parts = _RANGE.split(text)
    if len(parts) == 2:
        ends = [_parse_one(raw, part) for part in parts]
        if all(end and end.status != "unparsable" for end in ends):
            return ParsedDate(raw, "imprecise", "range")
    return None


# --- Date filters and event intervals -----------------------------------------------------------


@dataclass(frozen=True)
class DateFilter:
    """Either a period [start, end), or undated_only, or no date filter."""
    start: date | None = None
    end: date | None = None
    undated_only: bool = False


def _input_day(text: object, name: str) -> date:
    if not isinstance(text, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text, re.ASCII):
        raise InvalidInput(f"{name} must be a day YYYY-MM-DD, got {text!r}")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise InvalidInput(f"{name} is not a calendar day: {text!r}") from None


def date_filter(date_from=None, date_to=None, undated_only=False, *, max_days=None, required=False) -> DateFilter:
    """Validate a date filter: both bounds or none, from < to, never together with undated_only."""
    if (date_from is None) != (date_to is None):
        raise InvalidInput("A period needs both from and to")
    if date_from is None:
        if required:
            raise InvalidInput("A period [from, to) is required")
        return DateFilter(undated_only=bool(undated_only))
    if undated_only:
        raise InvalidInput("undated_only cannot be combined with a period")
    start, end = _input_day(date_from, "from"), _input_day(date_to, "to")
    if start >= end:
        raise InvalidInput("from must be before to")
    if max_days is not None and (end - start).days > max_days:
        raise InvalidInput(f"The period can be at most {max_days} days long")
    return DateFilter(start, end)


@dataclass(frozen=True)
class EventInterval:
    status: str                  # valid | invalid_interval | undated
    start: date | None = None
    end_exclusive: date | None = None


def event_interval(start: ParsedDate, end: ParsedDate) -> EventInterval:
    """K1: the end date is the last included day; no end means a one-day event."""
    if start.status != "usable":
        return EventInterval("undated")
    if end.status == "missing":
        return EventInterval("valid", start.day, start.day + timedelta(days=1))
    if end.status != "usable" or end.day < start.day:
        return EventInterval("invalid_interval", start.day)
    return EventInterval("valid", start.day, end.day + timedelta(days=1))


# --- Money --------------------------------------------------------------------------------------
# Source amounts are doubles. The intended decimal is the shortest text that reads back as the same
# double, i.e. repr(); PostgreSQL's amount_raw::numeric gives the same value. (Z1's `amount` column
# holds the float's full binary expansion, so it is not used.) Sums are exact; amounts are rounded
# to two places only for output, half away from zero, like PostgreSQL round(numeric, 2).


def to_decimal(value: float | None) -> Decimal | None:
    if value is None:
        return None
    amount = Decimal(repr(value))
    return abs(amount) if amount == 0 else amount  # -0.0 becomes 0


def format_amount(amount: Decimal | None) -> str | None:
    if amount is None:
        return None
    rounded = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{abs(rounded) if rounded == 0 else rounded:f}"  # never "-0.00"


# --- Cursors ------------------------------------------------------------------------------------
# A cursor stores the operation, its filters, the snapshot and the sort key of the last item.
# It is accepted only with the same operation, filters and snapshot.


def encode_cursor(operation: str, filters: dict, snapshot: str, after: list) -> str:
    data = {"op": operation, "filters": filters, "snapshot": snapshot, "after": after}
    return base64.urlsafe_b64encode(json.dumps(data, sort_keys=True).encode()).decode()


def decode_cursor(cursor: object, operation: str, filters: dict, snapshot: str) -> list:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except (AttributeError, ValueError):
        raise InvalidInput("Malformed cursor") from None
    if not isinstance(data, dict) or not isinstance(data.get("after"), list):
        raise InvalidInput("Malformed cursor")
    if (data.get("op"), data.get("filters"), data.get("snapshot")) != (operation, filters, snapshot):
        raise InvalidInput("The cursor belongs to other filters or another snapshot")
    return data["after"]
