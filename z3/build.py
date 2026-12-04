"""Build the MongoDB workspace from the pinned Parquet snapshot (model: docs/model.md).

    python -m z3.build

An explicit rebuild: drops the working database, imports every layer in batches, creates indexes,
checks that every source row arrived, and records snapshot, schema version and build status in
`_meta`. Running it again gives the same database. Operations only accept status "complete".
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from functools import lru_cache

import duckdb
from bson import Decimal128, Int64
from pymongo import ASCENDING as ASC, DESCENDING as DESC, IndexModel, UpdateOne

from z3 import rules
from z3.db import mongo_client, setting
from z3.source import LAYERS, MANIFEST_PATH, PROJECT_ROOT, REPO_ID, REVISION, load_manifest, layer_paths, sha256_of

SCHEMA_VERSION = "z3-model-1"
BATCH = 2000


# --- Conversions ----------------------------------------------------------------------------------

@lru_cache(maxsize=None)
def parsed(raw: str | None) -> rules.ParsedDate:
    return rules.parse_date(raw)


def utc(day: date | None) -> datetime | None:
    """BSON has no date-only type: a day is stored as midnight UTC."""
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc) if day else None


def date_info(raw: str | None, with_day: bool = False) -> dict:
    p = parsed(raw)
    info = {"raw": raw, "status": p.status, "precision": p.precision}
    if with_day:
        info["day"] = utc(p.usable_day)
    return info


def money(value: float | None) -> Decimal128 | None:
    amount = rules.to_decimal(value)
    return None if amount is None else Decimal128(amount)


def long(value: int | None) -> Int64 | None:
    return None if value is None else Int64(value)


def usable_year(raw: str | None) -> int | None:
    day = parsed(raw).usable_day
    return day.year if day else None


# --- Helpers --------------------------------------------------------------------------------------

def rows(con, sql: str):
    """Stream query results as dicts."""
    cursor = con.execute(sql)
    names = [column[0] for column in cursor.description]
    while chunk := cursor.fetchmany(5000):
        for row in chunk:
            yield dict(zip(names, row))


def insert(collection, documents) -> int:
    batch, count = [], 0
    for document in documents:
        batch.append(document)
        if len(batch) == BATCH:
            collection.insert_many(batch, ordered=False)
            count, batch = count + len(batch), []
    if batch:
        collection.insert_many(batch, ordered=False)
        count += len(batch)
    return count


def open_source() -> duckdb.DuckDBPyConnection:
    """DuckDB with one view per source layer and the Z3 rules as SQL functions."""
    (PROJECT_ROOT / "work").mkdir(exist_ok=True)
    con = duckdb.connect()
    con.execute(f"SET memory_limit='3GB'; SET threads=4; SET preserve_insertion_order=false; "
                f"SET temp_directory='{(PROJECT_ROOT / 'work').as_posix()}'")
    manifest = load_manifest()
    for layer in LAYERS:
        paths = ", ".join("'" + path.replace("\\", "/") + "'" for path in layer_paths(manifest, layer))
        con.execute(f"CREATE VIEW {layer.replace('/', '_')} AS SELECT * FROM read_parquet([{paths}])")
    special = {"null_handling": "special"}
    con.create_function("z3_type", rules.normalize_value_type, ["VARCHAR"], "VARCHAR", **special)
    con.create_function("z3_text", rules.normalize_text, ["VARCHAR"], "VARCHAR", **special)
    con.create_function("z3_year", usable_year, ["VARCHAR"], "INTEGER", **special)
    return con


# --- Derived tables in DuckDB ---------------------------------------------------------------------

def prepare_links(con) -> None:
    """Value IDs, confirmed value-document pairs and resolved event sources."""
    # Every distinct (type, text) of a supported type, normalized once. The supported raw type
    # spellings are found first (there are only a few distinct types) so the filter runs in SQL.
    supported = [t for (t,) in con.execute("SELECT DISTINCT entity_type FROM entities").fetchall()
                 if rules.normalize_value_type(t)]
    con.execute("""
        CREATE TABLE value_map AS
        SELECT entity_type, value, z3_type(entity_type) AS t, z3_text(value) AS x
        FROM (SELECT DISTINCT entity_type, value FROM entities WHERE list_contains(?, entity_type))""",
                [supported])
    pairs = con.execute("SELECT DISTINCT t, x FROM value_map WHERE x IS NOT NULL").fetchall()
    ids = rules.assign_value_ids(pairs)
    con.create_function("z3_value_id", lambda t, x: ids.get((t, x)), ["VARCHAR", "VARCHAR"], "VARCHAR",
                        null_handling="special")
    con.execute("CREATE TABLE value_ids AS SELECT *, z3_value_id(t, x) AS vid FROM value_map")
    con.execute("CREATE TABLE doc_keys AS SELECT id, file_key, dataset, date FROM documents")

    # One row per confirmed (document, value) with its number of mentions.
    con.execute("""
        CREATE TABLE doc_values AS
        SELECT e.document_id AS doc, m.vid, any_value(m.t) AS t, any_value(m.x) AS x, count(*) AS n
        FROM entities e
        JOIN value_ids m ON m.entity_type = e.entity_type AND m.value IS NOT DISTINCT FROM e.value
        JOIN doc_keys d ON d.id = e.document_id
        WHERE m.vid IS NOT NULL
        GROUP BY 1, 2""")

    # Event sources resolved by exact file_key; distinct events per document.
    con.execute("""
        CREATE TABLE event_links AS
        SELECT s.id, s.event_id, s.file_key, d.id AS doc
        FROM event_sources s LEFT JOIN doc_keys d ON d.file_key = s.file_key""")
    con.execute("""
        CREATE TABLE doc_event_lists AS
        SELECT doc, count(*) AS event_count, list({'id': event_id, 'headline': headline} ORDER BY event_id) AS evs
        FROM (SELECT DISTINCT l.doc, l.event_id, e.headline
              FROM event_links l JOIN derived_events e ON e.id = l.event_id WHERE l.doc IS NOT NULL)
        GROUP BY doc""")


# --- Collections ----------------------------------------------------------------------------------

DOCUMENT_SOURCE_FIELDS = ("is_photo", "has_handwriting", "has_stamps", "ocr_source", "additional_notes",
                          "page_number", "document_number", "char_count", "created_at", "email_fields")


def grouped(con, sql: str, key: str):
    """Stream (key, rows) groups from a query ordered by that key."""
    current, group = None, []
    for r in rows(con, sql):
        if group and r[key] != current:
            yield current, group
            group = []
        current = r[key]
        group.append(r)
    if group:
        yield current, group


def build_documents(con, db) -> None:
    """Documents with their texts; values are attached afterwards by attach_values."""
    documents, texts = [], []
    for r in rows(con, """
            SELECT d.*, e.event_count, e.evs
            FROM documents d LEFT JOIN doc_event_lists e ON e.doc = d.id"""):
        text = r["full_text"]
        documents.append({
            "_id": Int64(r["id"]),
            "file_key": r["file_key"],
            "dataset": r["dataset"],
            "type": {"raw": r["document_type"], "norm": rules.normalize_text(r["document_type"])},
            "date": date_info(r["date"]),
            "day": utc(parsed(r["date"]).usable_day),
            "text": {"preview": None if text is None else text[:500],
                     "more": text is not None and len(text) > 500},
            "value_count": 0,
            "values": [],
            "event_count": r["event_count"] or 0,
            "events": [{"id": Int64(e["id"]), "headline": e["headline"]} for e in r["evs"] or []],
            "source": {field: r[field] for field in DOCUMENT_SOURCE_FIELDS},
        })
        texts.append({"_id": Int64(r["id"]), "text": text})
        if len(documents) == BATCH:
            db.documents.insert_many(documents, ordered=False)
            db.document_texts.insert_many(texts, ordered=False)
            documents, texts = [], []
    if documents:
        db.documents.insert_many(documents, ordered=False)
        db.document_texts.insert_many(texts, ordered=False)


def attach_values(con, db) -> None:
    """documents.values: all confirmed values of a document, by mentions descending, then value ID."""
    updates = []
    for doc, values in grouped(con, "SELECT * FROM doc_values ORDER BY doc, n DESC, vid", "doc"):
        updates.append(UpdateOne({"_id": Int64(doc)}, {"$set": {
            "value_count": len(values),
            "values": [{"v": v["vid"], "t": v["t"], "x": v["x"], "n": v["n"]} for v in values]}}))
        if len(updates) == BATCH:
            db.documents.bulk_write(updates, ordered=False)
            updates = []
    if updates:
        db.documents.bulk_write(updates, ordered=False)


def build_values(con, db) -> None:
    """values: one document per value with its V3 summary by dataset and usable year."""
    con.execute("CREATE TABLE date_years AS SELECT date, z3_year(date) AS year FROM (SELECT DISTINCT date FROM doc_keys)")

    def value(vid, groups):
        return {"_id": vid, "type": groups[0]["t"], "text": groups[0]["x"],
                "docs": sum(g["docs"] for g in groups), "mentions": int(sum(g["mentions"] for g in groups)),
                "by_dataset_year": [{"dataset": g["dataset"], "year": g["year"], "docs": g["docs"]} for g in groups]}

    insert(db["values"], (value(vid, groups) for vid, groups in grouped(con, """
        SELECT v.vid, any_value(v.t) AS t, any_value(v.x) AS x, d.dataset, y.year,
               count(*) AS docs, sum(v.n) AS mentions
        FROM doc_values v JOIN doc_keys d ON d.id = v.doc
        JOIN date_years y ON y.date IS NOT DISTINCT FROM d.date
        GROUP BY v.vid, d.dataset, y.year
        ORDER BY v.vid, d.dataset ASC NULLS LAST, y.year ASC NULLS LAST""", "vid")))


def build_mentions(con, db) -> None:
    insert(db.mentions, ({
        "_id": Int64(r["id"]), "doc": long(r["document_id"]), "type": r["entity_type"], "value": r["value"],
        "normalized_value": r["normalized_value"], "value_id": r["vid"], "link": r["link"],
    } for r in rows(con, """
        SELECT e.*, m.vid,
               CASE WHEN m.t IS NULL THEN 'unsupported_type'
                    WHEN d.id IS NULL THEN 'document_not_found'
                    WHEN m.vid IS NULL THEN 'empty_value'
                    ELSE 'confirmed' END AS link
        FROM entities e
        LEFT JOIN value_ids m ON m.entity_type = e.entity_type AND m.value IS NOT DISTINCT FROM e.value
        LEFT JOIN doc_keys d ON d.id = e.document_id""")))


def build_chunks(con, db) -> None:
    insert(db.chunks, ({
        "_id": Int64(r["id"]), "doc": Int64(r["document_id"]), "index": r["chunk_index"],
        "index_missing": r["chunk_index"] is None, "content": r["content"],
        "char_start": r["char_start"], "char_end": r["char_end"], "token_count": r["token_count"],
    } for r in rows(con, "SELECT * FROM chunks")))


def build_events(con, db) -> int:
    participants, sources = defaultdict(list), defaultdict(list)
    for r in rows(con, "SELECT * FROM event_participants ORDER BY id"):
        participants[r["event_id"]].append({"id": Int64(r["id"]), "name": r["person_name"], "role": r["role"]})
    for r in rows(con, "SELECT * FROM event_links ORDER BY id"):
        sources[r["event_id"]].append({"id": Int64(r["id"]), "file_key": r["file_key"],
                                       "status": "resolved" if r["doc"] is not None else "unresolved",
                                       "doc": long(r["doc"])})
    events, longest = [], 0
    for r in rows(con, "SELECT * FROM derived_events"):
        interval = rules.event_interval(parsed(r["event_date"]), parsed(r["event_end_date"]))
        if interval.status == "valid":
            longest = max(longest, (interval.end_exclusive - interval.start).days)
        events.append({
            "_id": Int64(r["id"]), "type": r["event_type"], "headline": r["headline"],
            "location": r["location"], "narrative": r["narrative"],
            "start": date_info(r["event_date"], with_day=True),
            "end": date_info(r["event_end_date"], with_day=True),
            "interval": {"status": interval.status, "start": utc(interval.start),
                         "end_exclusive": utc(interval.end_exclusive)},
            "participants": participants[r["id"]],
            "sources": sources[r["id"]],
            "source": {"track": r["track"], "amount": money(r["amount"]), "currency": r["currency"],
                       "payer": r["payer"], "payee": r["payee"], "route_from": r["route_from"],
                       "route_to": r["route_to"], "aircraft": r["aircraft"],
                       "time_of_day": r["time_of_day"], "confidence": r["confidence"]},
        })
    insert(db.events, events)
    return longest  # longest valid event in days, used to bound the K1 range scan


TRANSACTION_SOURCE_FIELDS = ("merchant_raw", "location", "cardholder", "description", "card_type",
                             "account_digits", "statement_date", "flight_from", "flight_to", "flight_carrier",
                             "flight_departure", "flight_ticket", "flight_passenger", "source_page",
                             "extraction_model", "extraction_confidence")


def build_transactions(con, db) -> None:
    def transaction(r):
        day = parsed(r["transaction_date"]).usable_day
        return {
            "_id": Int64(r["id"]), "dataset": r["dataset"],
            "date": date_info(r["transaction_date"]), "day": utc(day),
            "month": day.strftime("%Y-%m") if day else None,
            "amount": money(r["amount"]), "currency": r["currency"],
            "merchant": r["merchant_name"], "category": r["merchant_category"],
            "file_key": r["file_key"], "doc": long(r["doc"]),
            "link": "resolved" if r["doc"] is not None else "unresolved",
            "source": {field: r[field] for field in TRANSACTION_SOURCE_FIELDS},
        }
    insert(db.transactions, map(transaction, rows(con, """
        SELECT t.*, d.id AS doc FROM financial_transactions t LEFT JOIN doc_keys d ON d.file_key = t.file_key""")))


def build_reference_layers(con, db) -> None:
    """Layers no operation reads, in simple form: one MongoDB document per source row."""
    def communication(r):
        doc = r.pop("doc")
        return {"_id": Int64(r.pop("id")), "doc": long(doc), "link": "resolved" if doc is not None else "unresolved",
                "call_date": date_info(r.pop("call_date"), with_day=True),
                "charge": money(r.pop("charge")), **r}
    insert(db.communication_records, map(communication, rows(con, """
        SELECT c.*, d.id AS doc FROM communication_records c LEFT JOIN doc_keys d ON d.file_key = c.file_key""")))
    for layer in ("persons", "kg_entities", "kg_relationships", "curated_docs"):
        insert(db[layer], ({"_id": Int64(r.pop("id")), **r} for r in rows(con, f"SELECT * FROM {layer}")))
    insert(db.provenance_runs, ({"_id": r.pop("run_id"), **r} for r in rows(con, "SELECT * FROM provenance_runs")))
    insert(db.provenance_files, ({"_id": {"file_key": r.pop("file_key"), "run_id": r.pop("run_id")}, **r}
                                 for r in rows(con, "SELECT * FROM provenance_files")))


# --- Validators and indexes -----------------------------------------------------------------------

LONG, INT, STRING, ARRAY = {"bsonType": "long"}, {"bsonType": ["int", "long"]}, {"bsonType": "string"}, {"bsonType": "array"}
DAY = {"bsonType": ["date", "null"]}
DATE = {"bsonType": "object", "required": ["raw", "status"],
        "properties": {"status": {"enum": ["usable", "missing", "imprecise", "unparsable", "out_of_window"]}}}
LINK = {"enum": ["resolved", "unresolved"]}


def schema(properties: dict) -> dict:
    """Server-side validator: these fields must exist and have these types."""
    return {"$jsonSchema": {"bsonType": "object", "required": list(properties), "properties": properties}}


VALIDATORS = {
    "documents": schema({
        "_id": LONG, "file_key": STRING, "dataset": STRING, "type": {"bsonType": "object", "required": ["raw", "norm"]},
        "date": DATE, "day": DAY, "text": {"bsonType": "object", "required": ["preview", "more"]},
        "value_count": INT, "event_count": INT, "events": ARRAY,
        "values": {"bsonType": "array", "items": {"bsonType": "object", "required": ["v", "t", "x", "n"],
                                                  "properties": {"t": {"enum": list(rules.VALUE_TYPES)}}}}}),
    "document_texts": schema({"_id": LONG, "text": {"bsonType": ["string", "null"]}}),
    "chunks": schema({"_id": LONG, "doc": LONG, "index_missing": {"bsonType": "bool"}}),
    "values": schema({"_id": {"bsonType": "string", "pattern": "^value:[0-9a-f]{20}(~[0-9]+)?$"},
                      "type": {"enum": list(rules.VALUE_TYPES)}, "text": STRING, "docs": INT, "mentions": INT,
                      "by_dataset_year": ARRAY}),
    "mentions": schema({"_id": LONG, "link": {"enum": ["confirmed", "unsupported_type", "document_not_found", "empty_value"]}}),
    "events": schema({"_id": LONG, "start": DATE, "end": DATE, "participants": ARRAY, "sources": ARRAY,
                      "interval": {"bsonType": "object", "required": ["status", "start", "end_exclusive"],
                                   "properties": {"status": {"enum": ["valid", "invalid_interval", "undated"]}}}}),
    "transactions": schema({"_id": LONG, "dataset": STRING, "date": DATE, "day": DAY,
                            "amount": {"bsonType": ["decimal", "null"]}, "link": LINK}),
    "communication_records": schema({"_id": LONG, "call_date": DATE, "link": LINK}),
}


def by(*fields) -> IndexModel:
    """Index on the given fields; a field ending in '-' is descending."""
    return IndexModel([(f[:-1], DESC) if f.endswith("-") else (f, ASC) for f in fields])


INDEXES = { 
    "documents": [
        IndexModel([("file_key", ASC)], unique=True),
        by("day-", "_id"), by("dataset", "day-", "_id"), by("type.norm", "day-", "_id"),
        by("dataset", "type.norm", "day-", "_id"),                                  # D1
        by("values.v", "day-", "_id"), by("values.v", "dataset", "day-", "_id"),    # V2 (multikey)
    ],
    "chunks": [by("doc", "index_missing", "index", "_id")],                           # D3
    "events": [by("interval.status", "interval.start", "_id"), by("interval.status", "_id")],  # K1
    "transactions": [by("doc", "day-", "_id"), by("day-", "_id"), by("dataset", "day-", "_id")],  # F1, F2
}


def create_indexes(db) -> None:
    for collection, indexes in INDEXES.items():
        db[collection].create_indexes(indexes)


# --- Completeness and source issues ---------------------------------------------------------------

def total_size(collection, field: str) -> int:
    result = list(collection.aggregate([{"$group": {"_id": None, "n": {"$sum": {"$size": f"${field}"}}}}]))
    return result[0]["n"] if result else 0


def check_counts(db) -> dict:
    """Every source row of every layer is in MongoDB, as a document or an embedded entry."""
    loaded = {
        "documents": db.documents.count_documents({}),
        "chunks": db.chunks.count_documents({}),
        "entities": db.mentions.count_documents({}),
        "persons": db.persons.count_documents({}),
        "kg_entities": db.kg_entities.count_documents({}),
        "kg_relationships": db.kg_relationships.count_documents({}),
        "derived_events": db.events.count_documents({}),
        "event_participants": total_size(db.events, "participants"),
        "event_sources": total_size(db.events, "sources"),
        "financial_transactions": db.transactions.count_documents({}),
        "communication_records": db.communication_records.count_documents({}),
        "curated_docs": db.curated_docs.count_documents({}),
        "provenance/runs": db.provenance_runs.count_documents({}),
        "provenance/files": db.provenance_files.count_documents({}),
    }
    counts = {layer: {"source": rows, "mongo": loaded[layer], "ok": rows == loaded[layer]}
              for layer, (_, rows) in LAYERS.items()}
    texts = db.document_texts.count_documents({})
    counts["document_texts"] = {"source": LAYERS["documents"][1], "mongo": texts, "ok": texts == LAYERS["documents"][1]}
    return counts


def largest_documents(db) -> dict:
    """The largest stored document of every collection in BSON bytes (the limit is 16 MiB)."""
    largest = {}
    for name in sorted(db.list_collection_names()):
        found = list(db[name].aggregate([{"$project": {"bytes": {"$bsonSize": "$$ROOT"}}},
                                         {"$sort": {"bytes": -1}}, {"$limit": 1}], allowDiskUse=True))
        largest[name] = {"bytes": found[0]["bytes"], "_id": found[0]["_id"]} if found else None
    return largest


def group_count(collection, field: str) -> dict:
    return {str(r["_id"]): r["n"] for r in collection.aggregate([{"$group": {"_id": f"${field}", "n": {"$sum": 1}}}])}


def source_issues(con, db) -> dict:
    """Known source problems, counted so the report can account for them."""
    resolved, unresolved = con.execute(
        "SELECT count(*) FILTER (WHERE doc IS NOT NULL), count(*) FILTER (WHERE doc IS NULL) FROM event_links").fetchone()
    return {
        "mention_links": group_count(db.mentions, "link"),
        "event_source_links": {"resolved": resolved, "unresolved": unresolved},
        "transaction_links": group_count(db.transactions, "link"),
        "communication_links": group_count(db.communication_records, "link"),
        "date_status": {
            "documents": group_count(db.documents, "date.status"),
            "events.start": group_count(db.events, "start.status"),
            "events.end": group_count(db.events, "end.status"),
            "transactions": group_count(db.transactions, "date.status"),
            "communication_records": group_count(db.communication_records, "call_date.status"),
        },
        "interval_status": group_count(db.events, "interval.status"),
        "missing_amounts": db.transactions.count_documents({"amount": None}),
        # Z1 quarantined these rows because PostgreSQL text cannot hold U+0000; MongoDB keeps them as-is.
        "texts_with_nul": con.execute("SELECT count(*) FROM documents WHERE contains(full_text, chr(0))").fetchone()[0],
        "chunks_with_nul": con.execute("SELECT count(*) FROM chunks WHERE contains(content, chr(0))").fetchone()[0],
    }


def save_build_record(db) -> None:
    """results/build.json: the _meta build record (layer counts, source issues, sizes, step times)."""
    results = PROJECT_ROOT / "results"
    results.mkdir(exist_ok=True)
    record = db["_meta"].find_one({"_id": "build"})
    (results / "build.json").write_text(json.dumps(record, indent=2, default=str) + "\n", encoding="utf-8")


# --- Main -----------------------------------------------------------------------------------------

def main() -> None:
    manifest_sha256 = sha256_of(MANIFEST_PATH)
    snapshot = {"repo": REPO_ID, "revision": REVISION, "manifest_sha256": manifest_sha256,
                "id": f"{REVISION[:12]}-{manifest_sha256[:12]}-{SCHEMA_VERSION}"}
    client = mongo_client()
    name = setting("MONGO_DB", "z3")
    client.drop_database(name)
    db = client[name]
    for collection, validator in VALIDATORS.items():
        db.create_collection(collection, validator=validator)
    meta = db["_meta"]
    meta.insert_one({"_id": "build", "status": "building", "schema_version": SCHEMA_VERSION, "snapshot": snapshot,
                     "unicode_version": rules.UNICODE_VERSION, "started_at": datetime.now(timezone.utc)})
    seconds = {}

    def step(label, function, *args):
        started = time.perf_counter()
        result = function(*args)
        seconds[label] = round(time.perf_counter() - started, 1)
        print(f"{label:20} {seconds[label]:>8.1f} s", flush=True)
        return result

    try:
        con = open_source()
        step("prepare links", prepare_links, con)
        step("documents + texts", build_documents, con, db)
        step("document values", attach_values, con, db)
        step("values", build_values, con, db)
        step("mentions", build_mentions, con, db)
        step("chunks", build_chunks, con, db)
        longest_event = step("events", build_events, con, db)
        step("transactions", build_transactions, con, db)
        step("reference layers", build_reference_layers, con, db)
        step("indexes", create_indexes, db)
        counts = step("completeness check", check_counts, db)
        issues = step("source issues", source_issues, con, db)
        largest = step("document sizes", largest_documents, db)
    except BaseException as error:
        meta.update_one({"_id": "build"}, {"$set": {"status": "failed", "error": repr(error), "seconds": seconds}})
        raise
    complete = all(check["ok"] for check in counts.values())
    meta.update_one({"_id": "build"}, {"$set": {
        "status": "complete" if complete else "failed", "finished_at": datetime.now(timezone.utc),
        "seconds": seconds, "counts": counts, "source_issues": issues, "largest_bson": largest,
        "k1_max_event_days": longest_event}})
    save_build_record(db)
    for layer, check in counts.items():
        if not check["ok"]:
            print(f"MISSING ROWS {layer}: source {check['source']:,}, MongoDB {check['mongo']:,}")
    print(f"Build {'complete' if complete else 'FAILED'}: snapshot {snapshot['id']}")
    if not complete:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
