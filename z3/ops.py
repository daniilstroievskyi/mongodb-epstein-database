"""The ten operations (assignment, section 5), read only from the MongoDB model.

    python -m z3.ops D1 dataset=DataSet9 from=2009-01-01 to=2010-01-01
    python -m z3.ops D2 document_id=document:1001
    python -m z3.ops V2 value_id=value:3f2ac91e07b44d5a19c2 cursor=...

Every list page has items, has_more and next_cursor. A missing document, value or event gives
{"status": "not_found"}; invalid input raises InvalidInput. IDs are returned as text
("document:1001"), days as "YYYY-MM-DD", amounts as decimal strings with two places.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from functools import cache

from z3 import rules
from z3.db import mongo_db
from z3.rules import InvalidInput, decode_cursor, encode_cursor, make_id, parse_id, parse_value_id

NOT_FOUND = {"status": "not_found"}


@cache
def db():
    return mongo_db()


@cache
def build() -> dict:
    meta = db()["_meta"].find_one({"_id": "build"})
    if not meta or meta["status"] != "complete":
        raise RuntimeError("The MongoDB workspace is not built; run python -m z3.build")
    return meta


def snapshot() -> str:
    return build()["snapshot"]["id"]


# --- Shared helpers -------------------------------------------------------------------------------

def day_text(value: datetime | None) -> str | None:
    return value.date().isoformat() if value else None


def as_day(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc) if text else None


def dates_params(dates: rules.DateFilter) -> dict:
    """The date filter as it is stored in a cursor."""
    return {"from": dates.start and dates.start.isoformat(), "to": dates.end and dates.end.isoformat(),
            "undated_only": dates.undated_only}


def date_query(date_filter: rules.DateFilter) -> dict:
    """[from, to) on the usable day; undated_only selects records without a usable day."""
    if date_filter.undated_only:
        return {"day": None}
    if date_filter.start:
        return {"day": {"$gte": as_day(date_filter.start.isoformat()), "$lt": as_day(date_filter.end.isoformat())}}
    return {}


def after_day_desc(key: list | None) -> dict:
    """Keyset for the order: usable day descending (no day last), then ID ascending."""
    if key is None:
        return {}
    day, last_id = as_day(key[0]), key[1]
    if day is None:
        return {"day": None, "_id": {"$gt": last_id}}
    return {"$or": [{"day": {"$lt": day}}, {"day": day, "_id": {"$gt": last_id}}, {"day": None}]}


def page(items: list, limit: int, operation: str, filters: dict, key) -> dict:
    """Cut one extra item off to get has_more; the cursor holds the sort key of the last item."""
    has_more = len(items) > limit
    items = items[:limit]
    cursor = encode_cursor(operation, filters, snapshot(), key(items[-1])) if has_more else None
    return {"items": items, "has_more": has_more, "next_cursor": cursor}


def cursor_key(cursor, operation: str, filters: dict):
    return None if cursor is None else decode_cursor(cursor, operation, filters, snapshot())


def both(*queries: dict) -> dict:
    queries = [q for q in queries if q]
    return {"$and": queries} if len(queries) > 1 else (queries[0] if queries else {})


CARD_FIELDS = {"file_key": 1, "dataset": 1, "type": 1, "date.status": 1, "day": 1}


def card(d: dict) -> dict:
    """The document card shared by D1, D2 and V2."""
    return {"document_id": make_id("document", d["_id"]), "file_key": d["file_key"], "dataset": d["dataset"],
            "type_raw": d["type"]["raw"], "type": d["type"]["norm"],
            "date": day_text(d["day"]), "date_status": d["date"]["status"]}


def value_item(v: dict) -> dict:
    return {"value_id": v["v"], "type": v["t"], "text": v["x"], "mentions": v["n"]}


def after_value(key: list | None) -> dict:
    """Values ordered by mentions descending, then value ID ascending; entries after the key."""
    if key is None:
        return {"$literal": True}
    return {"$or": [{"$lt": ["$$this.n", key[0]]},
                    {"$and": [{"$eq": ["$$this.n", key[0]]}, {"$gt": ["$$this.v", key[1]]}]}]}


def after_id(field: str, key: list | None) -> dict:
    return {"$literal": True} if key is None else {"$gt": [f"$$this.{field}", key[0]]}


# --- Documents ------------------------------------------------------------------------------------

def d1(dataset=None, type=None, date_from=None, date_to=None, undated_only=False, cursor=None) -> dict:
    """D1: documents, newest usable date first, undated last, then document ID; 20 per page."""
    dataset = rules.text_input(dataset, "dataset")
    doc_type = rules.normalize_text(rules.text_input(type, "type")) if type is not None else None
    if type is not None and doc_type is None:
        raise InvalidInput("type is empty after normalization")
    dates = rules.date_filter(date_from, date_to, undated_only)
    filters = {"dataset": dataset, "type": doc_type, **dates_params(dates)}
    key = cursor_key(cursor, "D1", filters)
    query = both({"dataset": dataset} if dataset is not None else {},
                 {"type.norm": doc_type} if doc_type is not None else {},
                 date_query(dates), after_day_desc(key))
    found = list(db().documents.find(query, CARD_FIELDS).sort([("day", -1), ("_id", 1)]).limit(21))
    result = page(found, 20, "D1", filters, lambda d: [day_text(d["day"]), d["_id"]])
    result["items"] = [card(d) for d in result["items"]]
    return result


def d2(document_id, events_cursor=None) -> dict:
    """D2: document detail, text preview, first 10 values and a page of related events."""
    doc_id = parse_id(document_id, "document")
    event_filters = {"document_id": doc_id}
    event_key = cursor_key(events_cursor, "D2.events", event_filters)
    found = list(db().documents.aggregate([
        {"$match": {"_id": doc_id}},
        {"$project": {**CARD_FIELDS, "date.raw": 1, "text": 1, "value_count": 1,
                      "values": {"$slice": ["$values", 10]},
                      "events": {"$slice": [{"$filter": {"input": "$events", "cond": after_id("id", event_key)}}, 21]}}},
    ]))
    if not found:
        return NOT_FOUND
    d = found[0]
    values = d["values"]
    values_cursor = (encode_cursor("V1", {"document_id": doc_id, "type": None}, snapshot(),
                                   [values[-1]["n"], values[-1]["v"]]) if d["value_count"] > 10 else None)
    events = page(d["events"], 20, "D2.events", event_filters, lambda e: [e["id"]])
    events["items"] = [{"event_id": make_id("event", e["id"]), "headline": e["headline"]} for e in events["items"]]
    return {"status": "ok", **card(d), "date_raw": d["date"]["raw"],
            "preview": d["text"]["preview"], "has_more_text": d["text"]["more"],
            "values": {"items": [value_item(v) for v in values], "has_more": d["value_count"] > 10,
                       "next_cursor": values_cursor},
            "events": events}


def document_text(document_id) -> dict:
    """The full original text of a document (linked from D2; not a measured operation)."""
    d = db().document_texts.find_one({"_id": parse_id(document_id, "document")})
    return NOT_FOUND if d is None else {"status": "ok", "document_id": make_id("document", d["_id"]), "text": d["text"]}


def d3(document_id, cursor=None) -> dict:
    """D3: chunks of a document by chunk_index (missing last), then chunk ID; 10 per page."""
    doc_id = parse_id(document_id, "document")
    filters = {"document_id": doc_id}
    key = cursor_key(cursor, "D3", filters)
    if db().documents.find_one({"_id": doc_id}, {"_id": 1}) is None:
        return NOT_FOUND
    after = {}
    if key:
        missing, index, last_id = key
        after = {"$or": [{"index_missing": {"$gt": missing}},
                         {"index_missing": missing, "index": {"$gt": index}},
                         {"index_missing": missing, "index": index, "_id": {"$gt": last_id}}]}
    found = list(db().chunks.find(both({"doc": doc_id}, after))
                 .sort([("index_missing", 1), ("index", 1), ("_id", 1)]).limit(11))
    result = page(found, 10, "D3", filters, lambda c: [c["index_missing"], c["index"], c["_id"]])
    result["items"] = [{"chunk_id": make_id("chunk", c["_id"]), "document_id": make_id("document", c["doc"]),
                        "chunk_index": c["index"], "content": c["content"], "char_start": c["char_start"],
                        "char_end": c["char_end"], "token_count": c["token_count"]} for c in result["items"]]
    return {"status": "ok", **result}


# --- Values ---------------------------------------------------------------------------------------

def v1(document_id, type=None, cursor=None) -> dict:
    """V1: values of a document by mentions descending, then value ID; 20 per page."""
    doc_id = parse_id(document_id, "document")
    value_type = rules.normalize_value_type(rules.text_input(type, "type")) if type is not None else None
    if type is not None and value_type is None:
        raise InvalidInput(f"type must be one of {', '.join(rules.VALUE_TYPES)}")
    filters = {"document_id": doc_id, "type": value_type}
    key = cursor_key(cursor, "V1", filters)
    condition = after_value(key)
    if value_type:
        condition = {"$and": [{"$eq": ["$$this.t", value_type]}, condition]}
    found = list(db().documents.aggregate([
        {"$match": {"_id": doc_id}},
        {"$project": {"values": {"$slice": [{"$filter": {"input": "$values", "cond": condition}}, 21]}}},
    ]))
    if not found:
        return NOT_FOUND
    result = page(found[0]["values"], 20, "V1", filters, lambda v: [v["n"], v["v"]])
    result["items"] = [value_item(v) for v in result["items"]]
    return {"status": "ok", "document_id": make_id("document", doc_id), **result}


def v2(value_id, dataset=None, date_from=None, date_to=None, undated_only=False, cursor=None) -> dict:
    """V2: documents with a value, newest usable date first, undated last, then document ID; 20 per page."""
    vid = parse_value_id(value_id)
    dataset = rules.text_input(dataset, "dataset")
    dates = rules.date_filter(date_from, date_to, undated_only)
    filters = {"value_id": vid, "dataset": dataset, **dates_params(dates)}
    key = cursor_key(cursor, "V2", filters)
    value = db()["values"].find_one({"_id": vid}, {"type": 1, "text": 1})
    if value is None:
        return NOT_FOUND
    query = both({"values.v": vid}, {"dataset": dataset} if dataset is not None else {},
                 date_query(dates), after_day_desc(key))
    found = list(db().documents.find(query, {**CARD_FIELDS, "values": {"$elemMatch": {"v": vid}}})
                 .sort([("day", -1), ("_id", 1)]).limit(21))
    result = page(found, 20, "V2", filters, lambda d: [day_text(d["day"]), d["_id"]])
    result["items"] = [{**card(d), "mentions": d["values"][0]["n"]} for d in result["items"]]
    return {"status": "ok", "value_id": vid, "type": value["type"], "text": value["text"], **result}


def v3(value_id) -> dict:
    """V3: exact summary of a value over the whole archive; all groups at once."""
    value = db()["values"].find_one({"_id": parse_value_id(value_id)})
    if value is None:
        return NOT_FOUND
    return {"status": "ok", "value_id": value["_id"], "type": value["type"], "text": value["text"],
            "documents": value["docs"], "mentions": value["mentions"],
            "groups": [{"dataset": g["dataset"], "year": g["year"], "documents": g["docs"]}
                       for g in value["by_dataset_year"]]}


# --- Calendar -------------------------------------------------------------------------------------

EVENT_FIELDS = {"headline": 1, "type": 1, "location": 1, "interval": 1, "start": 1, "end": 1}


def event_card(e: dict) -> dict:
    return {"event_id": make_id("event", e["_id"]), "headline": e["headline"], "type": e["type"],
            "start": day_text(e["interval"]["start"]), "end": day_text(e["end"]["day"]),
            "interval_status": e["interval"]["status"], "location": e["location"]}


def k1(mode, date_from=None, date_to=None, type=None, cursor=None) -> dict:
    """K1: events by mode: range (overlapping [from, to), at most 31 days), undated or invalid_interval."""
    event_type = rules.text_input(type, "type")
    if mode not in ("range", "undated", "invalid_interval"):
        raise InvalidInput("mode must be range, undated or invalid_interval")
    if mode == "range":
        dates = rules.date_filter(date_from, date_to, max_days=31, required=True)
    elif date_from is not None or date_to is not None:
        raise InvalidInput(f"mode {mode} has no date filter")
    filters = {"mode": mode, "type": event_type, "from": date_from, "to": date_to}
    key = cursor_key(cursor, "K1", filters)
    type_query = {"type": event_type} if event_type is not None else {}
    if mode == "range":
        start, end = as_day(dates.start.isoformat()), as_day(dates.end.isoformat())
        # An event that reaches `start` began at most k1_max_event_days before it.
        earliest = start - timedelta(days=build()["k1_max_event_days"])
        after = {} if key is None else {"$or": [{"interval.start": {"$gt": as_day(key[0])}},
                                                {"interval.start": as_day(key[0]), "_id": {"$gt": key[1]}}]}
        query = both({"interval.status": "valid", "interval.start": {"$gte": earliest, "$lt": end},
                      "interval.end_exclusive": {"$gt": start}}, type_query, after)
        sort, sort_key = [("interval.start", 1), ("_id", 1)], lambda e: [day_text(e["interval"]["start"]), e["_id"]]
    else:
        after = {} if key is None else {"_id": {"$gt": key[0]}}
        query = both({"interval.status": mode}, type_query, after)
        sort, sort_key = [("_id", 1)], lambda e: [e["_id"]]
    found = list(db().events.find(query, EVENT_FIELDS).sort(sort).limit(21))
    result = page(found, 20, "K1", filters, sort_key)
    result["items"] = [event_card(e) for e in result["items"]]
    return result


def k2(event_id, participants_cursor=None, sources_cursor=None) -> dict:
    """K2: event detail with separately paged participants and sources (20 each, by source ID)."""
    eid = parse_id(event_id, "event")
    filters = {"event_id": eid}
    p_key = cursor_key(participants_cursor, "K2.participants", filters)
    s_key = cursor_key(sources_cursor, "K2.sources", filters)
    found = list(db().events.aggregate([
        {"$match": {"_id": eid}},
        {"$project": {**EVENT_FIELDS, "narrative": 1,
                      "participants": {"$slice": [{"$filter": {"input": "$participants", "cond": after_id("id", p_key)}}, 21]},
                      "sources": {"$slice": [{"$filter": {"input": "$sources", "cond": after_id("id", s_key)}}, 21]}}},
    ]))
    if not found:
        return NOT_FOUND
    e = found[0]
    participants = page(e["participants"], 20, "K2.participants", filters, lambda p: [p["id"]])
    participants["items"] = [{"participant_id": make_id("event_participant", p["id"]), "name": p["name"],
                              "role": p["role"]} for p in participants["items"]]
    sources = page(e["sources"], 20, "K2.sources", filters, lambda s: [s["id"]])
    sources["items"] = [{"source_id": make_id("event_source", s["id"]), "file_key": s["file_key"],
                         "status": s["status"], "document_id": s["doc"] and make_id("document", s["doc"])}
                        for s in sources["items"]]
    return {"status": "ok", **event_card(e), "start_raw": e["start"]["raw"], "end_raw": e["end"]["raw"],
            "narrative": e["narrative"], "participants": participants, "sources": sources}


# --- Finance --------------------------------------------------------------------------------------

def finance_query(dataset, date_from, date_to, undated_only, currency, category) -> tuple[dict, dict]:
    dates = rules.date_filter(date_from, date_to, undated_only)
    exact = {"dataset": rules.text_input(dataset, "dataset"), "currency": rules.text_input(currency, "currency"),
             "category": rules.text_input(category, "category")}
    query = both({field: value for field, value in exact.items() if value is not None}, date_query(dates))
    return query, {**exact, **dates_params(dates)}


def f1(dataset=None, date_from=None, date_to=None, undated_only=False, currency=None, category=None,
       document_id=None, cursor=None) -> dict:
    """F1: transactions by their own usable date descending (undated last), then ID; 20 per page."""
    query, filters = finance_query(dataset, date_from, date_to, undated_only, currency, category)
    doc_id = parse_id(document_id, "document") if document_id is not None else None
    filters["document_id"] = doc_id
    key = cursor_key(cursor, "F1", filters)
    if doc_id is not None:
        if db().documents.find_one({"_id": doc_id}, {"_id": 1}) is None:
            return NOT_FOUND
        query = both(query, {"doc": doc_id})
    found = list(db().transactions.find(both(query, after_day_desc(key))).sort([("day", -1), ("_id", 1)]).limit(21))
    result = page(found, 20, "F1", filters, lambda t: [day_text(t["day"]), t["_id"]])
    result["items"] = [{
        "transaction_id": make_id("transaction", t["_id"]), "dataset": t["dataset"],
        "date": day_text(t["day"]), "date_status": t["date"]["status"],
        "amount": rules.format_amount(t["amount"] and t["amount"].to_decimal()), "currency": t["currency"],
        "merchant": t["merchant"], "category": t["category"], "file_key": t["file_key"],
        "document_id": t["doc"] and make_id("document", t["doc"]), "link_status": t["link"],
    } for t in result["items"]]
    return result


def f2(dataset=None, date_from=None, date_to=None, undated_only=False, currency=None, category=None) -> dict:
    """F2: transactions grouped by dataset, month, currency and category; all groups at once."""
    query, _ = finance_query(dataset, date_from, date_to, undated_only, currency, category)
    keys = ("dataset", "month", "currency", "category")
    groups = db().transactions.aggregate([
        {"$match": query},
        {"$group": {"_id": {k: f"${k}" for k in keys}, "transactions": {"$sum": 1},
                    "known": {"$sum": {"$cond": [{"$eq": ["$amount", None]}, 0, 1]}},
                    "total": {"$sum": "$amount"}}},
        # Ascending with missing values last: sort by "is missing" first, then by the value.
        {"$addFields": {f"missing_{k}": {"$eq": [{"$ifNull": [f"$_id.{k}", None]}, None]} for k in keys}},
        {"$sort": {field: 1 for k in keys for field in (f"missing_{k}", f"_id.{k}")}},
    ])
    return {"groups": [{
        **{k: g["_id"].get(k) for k in keys}, "transactions": g["transactions"],
        "known_amounts": g["known"], "missing_amounts": g["transactions"] - g["known"],
        "sum": rules.format_amount(g["total"].to_decimal()) if g["known"] else None,
    } for g in groups]}


def communication_record(record_id) -> dict:
    """Control lookup of one communication record by its source ID (section 7; not a measured operation)."""
    r = db().communication_records.find_one({"_id": parse_id(record_id, "communication_record")})
    if r is None:
        return NOT_FOUND
    doc, call_date, charge = r.pop("doc"), r.pop("call_date"), r.pop("charge")
    return {"status": "ok", "record_id": make_id("communication_record", r.pop("_id")),
            "document_id": doc and make_id("document", doc), "link_status": r.pop("link"),
            "call_date": {**call_date, "day": day_text(call_date["day"])},
            "charge": rules.format_amount(charge and charge.to_decimal()), **r}


OPERATIONS = {"D1": d1, "D2": d2, "D3": d3, "V1": v1, "V2": v2, "V3": v3, "K1": k1, "K2": k2, "F1": f1, "F2": f2,
              "TEXT": document_text, "CALL": communication_record}


def main(argv: list[str]) -> None:
    """python -m z3.ops OP name=value ...  (from/to are the period; true/false for undated_only)."""
    if not argv or argv[0].upper() not in OPERATIONS:
        raise SystemExit(f"usage: python -m z3.ops {{{','.join(OPERATIONS)}}} name=value ...")
    params = {}
    for arg in argv[1:]:
        name, _, value = arg.partition("=")
        name = {"from": "date_from", "to": "date_to"}.get(name, name)
        params[name] = {"true": True, "false": False}.get(value, value)
    try:
        result = OPERATIONS[argv[0].upper()](**params)
    except InvalidInput as error:
        result = {"status": "error", "error": str(error)}
    sys.stdout.reconfigure(encoding="utf-8")  # source texts are Unicode; Windows pipes default to cp1252
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main(sys.argv[1:])
