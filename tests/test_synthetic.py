"""Synthetic test, kept apart from the source snapshot and the benchmark (section 7).

The snapshot has no event with an invalid interval, so three made-up events go through the real
importer code (build.build_events) into a separate MongoDB database, z3_synthetic, and K1/K2 run
on it. Needs the MongoDB container; skipped when it is not reachable.
"""

import duckdb
import pytest

from z3 import build, ops
from z3.db import mongo_client

EVENTS = [  # id, start, end
    (1, "2005-03-10", "2005-03-08"),   # ends before it starts -> invalid_interval
    (2, "2005-03-10", "sometime"),     # unparsable end         -> invalid_interval
    (3, "2005-03-10", "2005-03-12"),   # control: valid, three days
]


@pytest.fixture
def synthetic_db(monkeypatch):
    client = mongo_client(serverSelectionTimeoutMS=2000)
    try:
        client.admin.command("ping")
    except Exception:
        pytest.skip("MongoDB is not running")
    client.drop_database("z3_synthetic")
    db = client["z3_synthetic"]
    db.create_collection("events", validator=build.VALIDATORS["events"])
    db.events.create_indexes(build.INDEXES["events"])

    con = duckdb.connect()
    con.execute("CREATE TABLE event_participants (id BIGINT, event_id BIGINT, person_name VARCHAR, role VARCHAR)")
    con.execute("CREATE TABLE event_links (id BIGINT, event_id BIGINT, file_key VARCHAR, doc BIGINT)")
    con.execute("""CREATE TABLE derived_events (id BIGINT, event_date VARCHAR, event_end_date VARCHAR,
        event_type VARCHAR, headline VARCHAR, location VARCHAR, narrative VARCHAR, track VARCHAR, amount DOUBLE,
        currency VARCHAR, payer VARCHAR, payee VARCHAR, route_from VARCHAR, route_to VARCHAR, aircraft VARCHAR,
        time_of_day VARCHAR, confidence VARCHAR)""")
    for event_id, start, end in EVENTS:
        con.execute("INSERT INTO derived_events (id, event_date, event_end_date, event_type, headline) "
                    "VALUES (?, ?, ?, 'meeting', ?)", [event_id, start, end, f"Synthetic event {event_id}"])
    longest = build.build_events(con, db)
    db["_meta"].insert_one({"_id": "build", "status": "complete", "snapshot": {"id": "synthetic"},
                            "k1_max_event_days": longest})

    monkeypatch.setattr(ops, "db", lambda: db)
    ops.build.cache_clear()
    yield db
    ops.build.cache_clear()
    client.drop_database("z3_synthetic")


def test_invalid_intervals_are_listed_by_k1(synthetic_db):
    result = ops.k1("invalid_interval")
    assert [e["event_id"] for e in result["items"]] == ["event:1", "event:2"]
    assert all(e["interval_status"] == "invalid_interval" and e["start"] == "2005-03-10" for e in result["items"])
    assert result["has_more"] is False


def test_invalid_intervals_are_not_in_a_period(synthetic_db):
    result = ops.k1("range", "2005-03-10", "2005-03-11")
    assert [e["event_id"] for e in result["items"]] == ["event:3"]
    assert ops.k1("range", "2005-03-12", "2005-03-13")["items"][0]["end"] == "2005-03-12"  # last included day


def test_k2_shows_an_invalid_interval(synthetic_db):
    event = ops.k2("event:1")
    assert (event["interval_status"], event["start_raw"], event["end_raw"]) == ("invalid_interval", "2005-03-10", "2005-03-08")
    assert event["participants"]["items"] == [] and event["sources"]["items"] == []
