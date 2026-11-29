"""Unit tests of z3/rules.py (synthetic inputs, kept separate from the source snapshot)."""

import importlib.util
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from z3 import rules
from z3.rules import InvalidInput


def test_normalize_text():
    assert rules.normalize_text("Alice\tSMITH") == "alice smith"     # assignment example
    assert rules.normalize_text("Straße") == "strasse"               # assignment example
    assert rules.normalize_text(" A\x00LICE   ＳＭＩＴＨ\n") == "alice smith"  # U+0000, NFKC
    assert rules.normalize_text(" \x00\t") is None                   # empty result: no value
    assert rules.normalize_text(None) is None


def test_value_type():
    assert rules.normalize_value_type(" Person ") == "person"
    assert rules.normalize_value_type("date") is None


def test_ids():
    assert rules.make_id("document", 2**63 - 1) == "document:9223372036854775807"
    assert rules.parse_id("document:9223372036854775807", "document") == 2**63 - 1
    for bad in ["event:1", "document:", "document:01", "document:1.5", "document:9223372036854775808", 7]:
        with pytest.raises(InvalidInput):
            rules.parse_id(bad, "document")


def test_value_ids_and_collisions(monkeypatch):
    a = rules.value_id("person", "alice smith")
    assert a == rules.value_id("person", "alice smith") != rules.value_id("location", "alice smith")
    assert rules.parse_value_id(a) == a
    # Force collisions by keeping one hex digit of the hash: every pair must still get its own ID.
    real = rules.value_id
    monkeypatch.setattr(rules, "value_id", lambda t, s: real(t, s)[:7] + "0" * 19)
    pairs = [("person", f"name {i}") for i in range(50)]
    ids = rules.assign_value_ids(pairs)
    assert len(set(ids.values())) == 50
    assert ids == rules.assign_value_ids(reversed(pairs))  # input order does not matter


@pytest.mark.parametrize("raw, status, day", [
    (None, "missing", None),
    ("  ", "missing", None),
    ("2005-07-04", "usable", date(2005, 7, 4)),
    ("2005-07-04T23:30:00-05:00", "usable", date(2005, 7, 4)),       # the day as written
    ("7/4/2005", "usable", date(2005, 7, 4)),                        # US month/day/year
    ("7-4-05", "usable", date(2005, 7, 4)),
    ("2005/7/4", "usable", date(2005, 7, 4)),
    ("July 4, 2005", "usable", date(2005, 7, 4)),
    ("Jul. 4th 2005", "usable", date(2005, 7, 4)),
    ("4 July 2005", "usable", date(2005, 7, 4)),
    ("Mon, 4 Jul 2005 10:22:33 +0000", "usable", date(2005, 7, 4)),  # weekday and time
    ("Monday, July 4, 2005", "usable", date(2005, 7, 4)),
    ("Mon 7/4/2005 1:14:08 PM", "usable", date(2005, 7, 4)),
    ("1/1/26", "usable", date(2026, 1, 1)),                          # two-digit years
    ("1/1/27", "usable", date(1927, 1, 1)),
    ("1900-01-01", "usable", date(1900, 1, 1)),                      # window edges
    ("2026-12-31", "usable", date(2026, 12, 31)),
    ("1899-12-31", "out_of_window", date(1899, 12, 31)),
    ("1/1/4501", "out_of_window", date(4501, 1, 1)),
    ("2005", "imprecise", None),
    ("2005-07", "imprecise", None),
    ("July 2005", "imprecise", None),
    ("9/1/09 to 9/30/09", "imprecise", None),                        # range: no day is chosen
    ("September 25, 2009 - September 29, 2009", "imprecise", None),
    ("Tue 7/4/2005", "unparsable", None),                            # wrong weekday
    ("13/1/2005", "unparsable", None),                               # not reread as day/month
    ("2/30/2005", "unparsable", None),
    ("2005-02-29", "unparsable", None),
    ("04282014", "unparsable", None),                                # ambiguous, not guessed
    ("tomorrow", "unparsable", None),
])
def test_parse_date(raw, status, day):
    parsed = rules.parse_date(raw)
    assert (parsed.status, parsed.usable_day or parsed.day) == (status, day)


def test_z1_date_results_are_kept():
    """Every form the Z1 parser accepted gives the same meaning in Z3."""
    path = Path(__file__).parents[1] / "z1_reference" / "scripts" / "z1_transform.py"
    spec = importlib.util.spec_from_file_location("z1_transform", path)
    z1 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(z1)
    for raw in ["2005", "2005-07", "2005-07-04", "2005-07-04 10:00:00", "2005-07-04T10:00:00.5+02:00",
                "2005-13", "2005-02-30", "1850-01-01"]:
        old, new = z1.parse_date(raw), rules.parse_date(raw)
        if old["state"] == "invalid":
            assert new.status == "unparsable"
        elif old["precision"] in ("year", "month"):
            assert (new.status, new.precision) == ("imprecise", old["precision"])
        else:
            assert new.day == date.fromisoformat(raw[:10])


def test_date_filter():
    assert rules.date_filter("2026-01-01", "2027-01-01").end == date(2027, 1, 1)
    assert rules.date_filter(undated_only=True).undated_only
    for args, kwargs in [(("2026-01-01", None), {}), (("2026-01-02", "2026-01-01"), {}),
                         (("2026-1-1", "2026-02-01"), {}), (("2026-01-01", "2026-02-01"), {"undated_only": True}),
                         (("2026-01-01", "2026-02-02"), {"max_days": 31}), ((), {"required": True})]:
        with pytest.raises(InvalidInput):
            rules.date_filter(*args, **kwargs)


@pytest.mark.parametrize("start, end, expected", [
    ("2010-05-01", None, ("valid", date(2010, 5, 1), date(2010, 5, 2))),         # one-day event
    ("2010-05-01", "2010-05-03", ("valid", date(2010, 5, 1), date(2010, 5, 4))),  # end is included
    ("2010-05-03", "2010-05-01", ("invalid_interval", date(2010, 5, 3), None)),   # end before start
    ("2010-05-01", "May 2010", ("invalid_interval", date(2010, 5, 1), None)),     # end not usable
    (None, "2010-05-01", ("undated", None, None)),
])
def test_event_interval(start, end, expected):
    interval = rules.event_interval(rules.parse_date(start), rules.parse_date(end))
    assert (interval.status, interval.start, interval.end_exclusive) == expected


def test_money():
    assert rules.to_decimal(-3824.045) == Decimal("-3824.045")       # not the float's binary expansion
    assert rules.to_decimal(None) is None
    assert rules.format_amount(Decimal("-3824.045")) == "-3824.05"   # half away from zero
    assert rules.format_amount(Decimal("-0.004")) == "0.00"
    assert rules.format_amount(None) is None


def test_cursor():
    filters = {"dataset": "DataSet9"}
    cursor = rules.encode_cursor("D1", filters, "snap-1", ["2009-06-22", "document:12"])
    assert rules.decode_cursor(cursor, "D1", filters, "snap-1") == ["2009-06-22", "document:12"]
    for args in [("D1", {"dataset": "DataSet8"}, "snap-1"), ("V2", filters, "snap-1"), ("D1", filters, "snap-2")]:
        with pytest.raises(InvalidInput):
            rules.decode_cursor(cursor, *args)
    for bad in ["not a cursor", None, 5]:
        with pytest.raises(InvalidInput):
            rules.decode_cursor(bad, "D1", filters, "snap-1")
