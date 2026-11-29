"""The ten operations in SQL over the Z1 PostgreSQL database: the independent reference (section 7).

    python -m z3.sql_ops prepare     # helper schema z3_ref, extra indexes, ANALYZE (about 1 min)

Results are computed from Z1's relational tables (schema z1), never from MongoDB. Three Z3 rules
cannot be written exactly in SQL: Unicode NFKC + casefold, the value-ID hash and the date parser.
`prepare` applies them once in Python (z3.rules) to the distinct raw values found in Z1 and stores
the results as helper tables, which section 8 allows ("spoločné pomocné údaje pre identitu alebo
normalizáciu"). It also stores the metadata of the 11 documents Z1 quarantined because PostgreSQL
text cannot hold U+0000; their texts and the 63 chunks of those rows stay absent from Z1.

Each function takes the same parameters as z3.ops and returns the same JSON. A cursor here is the
plain sort key of the last item, the key a MongoDB cursor encodes; `limit` changes the page size
(the checks read whole lists in one page) and `skip` (V2 only) starts at a deep page.
"""

from __future__ import annotations

import sys
import time
from datetime import date
from functools import cache

from psycopg.rows import dict_row

from z3 import rules
from z3.db import pg_connect
from z3.rules import InvalidInput, make_id, parse_id, parse_value_id

NOT_FOUND = {"status": "not_found"}

# --- Helper data ----------------------------------------------------------------------------------

VIEWS = """
-- Z1 documents plus the metadata of the 11 quarantined ones, with Z3's type and date rules.
CREATE VIEW z3_ref.documents AS
SELECT d.source_id AS id, d.file_key, d.dataset, d.document_type AS type_raw, t.norm AS type_norm,
       d.date_raw, coalesce(x.status, 'missing') AS date_status, x.day, d.full_text
FROM (SELECT source_id, file_key, dataset, document_type, date_raw, full_text FROM z1.documents
      UNION ALL
      SELECT source_id, file_key, dataset, document_type, date_raw, NULL FROM z3_ref.quarantined_documents) d
LEFT JOIN z3_ref.document_types t ON t.raw = d.document_type
LEFT JOIN z3_ref.dates x ON x.raw = d.date_raw;

-- Confirmed values of a document: mentions of a supported type, non-empty text, existing document.
CREATE VIEW z3_ref.document_values AS
SELECT m.raw_document_id AS doc, v.value_id, v.type, v.text, count(*) AS n
FROM z1.mentions m
JOIN z3_ref.value_ids v ON v.entity_type = m.entity_type AND v.value_raw = m.value_raw
WHERE EXISTS (SELECT 1 FROM z3_ref.documents d WHERE d.id = m.raw_document_id)
GROUP BY m.raw_document_id, v.value_id, v.type, v.text;

-- Events with the K1 interval: the end date is the last included day, no end means one day.
CREATE VIEW z3_ref.events AS
SELECT e.source_id AS id, e.event_type AS type, e.headline, e.location, e.narrative,
       e.event_date_raw AS start_raw, e.event_end_date_raw AS end_raw, x.day AS end_day,
       s.day AS interval_start, i.status AS interval_status,
       CASE WHEN i.status = 'valid' THEN coalesce(x.day, s.day) + 1 END AS end_exclusive
FROM z1.events e
LEFT JOIN z3_ref.dates s ON s.raw = e.event_date_raw
LEFT JOIN z3_ref.dates x ON x.raw = e.event_end_date_raw
CROSS JOIN LATERAL (SELECT CASE
    WHEN coalesce(s.status, 'missing') <> 'usable' THEN 'undated'
    WHEN coalesce(x.status, 'missing') = 'missing' THEN 'valid'
    WHEN x.status <> 'usable' OR x.day < s.day THEN 'invalid_interval'
    ELSE 'valid' END AS status) i;

-- Transactions with their own date; the amount is the decimal the source double denotes.
CREATE VIEW z3_ref.transactions AS
SELECT t.source_id AS id, t.dataset, coalesce(x.status, 'missing') AS date_status, x.day,
       to_char(x.day, 'YYYY-MM') AS month, t.amount_raw::numeric AS amount, t.currency_raw AS currency,
       t.merchant_name AS merchant, t.merchant_category AS category, t.file_key, d.id AS doc
FROM z1.financial_transactions t
LEFT JOIN z3_ref.dates x ON x.raw = t.transaction_date_raw
LEFT JOIN z3_ref.documents d ON d.file_key = t.file_key;
"""

# Extra indexes on the Z3 copy of the Z1 database (allowed by section 8), plus helper-table indexes.
INDEXES = """
CREATE INDEX IF NOT EXISTS z3_mentions_document ON z1.mentions (raw_document_id);
CREATE INDEX IF NOT EXISTS z3_mentions_value ON z1.mentions USING hash (value_raw);
CREATE INDEX IF NOT EXISTS z3_event_sources_event ON z1.event_sources (event_id, source_id);
CREATE INDEX IF NOT EXISTS z3_event_sources_file_key ON z1.event_sources (file_key);
CREATE INDEX IF NOT EXISTS z3_event_participants_event ON z1.event_participants (event_id, source_id);
CREATE INDEX IF NOT EXISTS z3_transactions_file_key ON z1.financial_transactions (file_key);
CREATE INDEX ON z3_ref.value_ids USING hash (value_raw);
CREATE INDEX ON z3_ref.value_ids (value_id);
CREATE UNIQUE INDEX ON z3_ref.dates (raw);
CREATE UNIQUE INDEX ON z3_ref.document_types (raw);
CREATE UNIQUE INDEX ON z3_ref.quarantined_documents (source_id);
CREATE UNIQUE INDEX ON z3_ref.quarantined_documents (file_key);
"""


def copy_rows(connection, table: str, rows) -> int:
    count = 0
    with connection.cursor() as cursor, cursor.copy(f"COPY {table} FROM STDIN") as copy:
        for row in rows:
            copy.write_row(row)
            count += 1
    return count


def quarantined_rows() -> tuple[list, list]:
    """The source rows Z1 quarantined: documents whose text holds U+0000, and the chunks that do or
    that belong to such a document. Read from the pinned Parquet snapshot."""
    import duckdb

    from z3.source import layer_paths, load_manifest

    manifest = load_manifest()
    paths = {layer: [p.replace("\\", "/") for p in layer_paths(manifest, layer)] for layer in ("documents", "chunks")}
    con = duckdb.connect()
    documents = con.execute("""
        SELECT id, file_key, dataset, document_type, date FROM read_parquet(?)
        WHERE contains(full_text, chr(0)) ORDER BY id""", [paths["documents"]]).fetchall()
    chunks = con.execute("""
        SELECT id, document_id FROM read_parquet(?)
        WHERE contains(content, chr(0)) OR list_contains(?, document_id) ORDER BY id""",
                         [paths["chunks"], [d[0] for d in documents]]).fetchall()
    return documents, chunks


def prepare() -> None:
    started = time.perf_counter()
    with pg_connect("z3-prepare") as c:
        c.execute("SET work_mem = '256MB'")
        c.execute("DROP SCHEMA IF EXISTS z3_ref CASCADE")
        c.execute("CREATE SCHEMA z3_ref")

        # Quarantined rows, checked against Z1's own quarantine record.
        documents, chunks = quarantined_rows()
        expected = dict(c.execute("""
            SELECT f.layer, count(*) FROM z1_audit.quarantined_rows q JOIN z1_audit.source_files f USING (file_id)
            GROUP BY f.layer""").fetchall())
        if (len(documents), len(chunks)) != (expected.get("documents"), expected.get("chunks")):
            raise RuntimeError(f"Quarantine mismatch: {len(documents)} documents, {len(chunks)} chunks, Z1 {expected}")
        c.execute("CREATE TABLE z3_ref.quarantined_documents (source_id bigint, file_key text, dataset text, "
                  "document_type text, date_raw text)")
        copy_rows(c, "z3_ref.quarantined_documents", documents)
        c.execute("CREATE TABLE z3_ref.quarantined_chunks (source_id bigint, document_id bigint)")
        copy_rows(c, "z3_ref.quarantined_chunks", chunks)

        # Value identity: every distinct (entity type, raw value) of a supported type.
        types = [t for (t,) in c.execute("SELECT DISTINCT entity_type FROM z1.mentions") if rules.normalize_value_type(t)]
        mapped = []
        for entity_type, raw in c.execute("SELECT DISTINCT entity_type, value_raw FROM z1.mentions "
                                          "WHERE entity_type = ANY(%s) AND value_raw IS NOT NULL", [types]):
            text = rules.normalize_text(raw)
            if text is not None:
                mapped.append((entity_type, raw, rules.normalize_value_type(entity_type), text))
        ids = rules.assign_value_ids((t, x) for _, _, t, x in mapped)
        c.execute("CREATE TABLE z3_ref.value_ids (entity_type text, value_raw text, value_id text, type text, text text)")
        copy_rows(c, "z3_ref.value_ids", ((e, raw, ids[t, x], t, x) for e, raw, t, x in mapped))

        # Date parsing: every distinct raw date of documents, events and transactions.
        raws = {raw for (raw,) in c.execute("""
            SELECT date_raw FROM z1.documents UNION SELECT event_date_raw FROM z1.events
            UNION SELECT event_end_date_raw FROM z1.events
            UNION SELECT transaction_date_raw FROM z1.financial_transactions""") if raw is not None}
        raws |= {d[4] for d in documents if d[4] is not None}
        c.execute("CREATE TABLE z3_ref.dates (raw text, status text, day date)")
        copy_rows(c, "z3_ref.dates", ((raw, p.status, p.usable_day) for raw in raws for p in [rules.parse_date(raw)]))

        # Document type normalization.
        kinds = {raw for (raw,) in c.execute("SELECT DISTINCT document_type FROM z1.documents") if raw is not None}
        kinds |= {d[3] for d in documents if d[3] is not None}
        c.execute("CREATE TABLE z3_ref.document_types (raw text, norm text)")
        copy_rows(c, "z3_ref.document_types", ((raw, rules.normalize_text(raw)) for raw in kinds))

        c.execute(VIEWS)
        c.execute(INDEXES)
        c.execute("ANALYZE")
        seconds = round(time.perf_counter() - started, 1)
        c.execute(f"CREATE TABLE z3_ref.preparation AS SELECT now() AS prepared_at, {seconds} AS seconds")
        print(f"z3_ref prepared: {len(ids)} values, {len(raws)} raw dates, {len(kinds)} document types, "
              f"{len(documents)} quarantined documents, {len(chunks)} quarantined chunks "
              f"in {seconds} s")


# --- Shared helpers -------------------------------------------------------------------------------

@cache
def connection():
    """One session for all operations, set up for this machine: 64 MB per sort or hash instead of the
    default 4 MB, and the random-read cost of an SSD (1.1) instead of the spinning-disk default (4)."""
    connection = pg_connect("z3-sql-ops")
    connection.execute("SET work_mem = '64MB'")
    connection.execute("SET random_page_cost = 1.1")
    return connection


def query(sql: str, params: dict | None = None) -> list[dict]:
    with connection().cursor(row_factory=dict_row) as cursor:
        return cursor.execute(sql, params).fetchall()


def iso(day) -> str | None:
    return day.isoformat() if day else None


def page(items: list, limit: int, key) -> dict:
    has_more = len(items) > limit
    items = items[:limit]
    return {"items": items, "has_more": has_more, "next_cursor": key(items[-1]) if has_more else None}


def where(*conditions: str) -> str:
    return " AND ".join(c for c in conditions if c) or "TRUE"


def date_condition(dates: rules.DateFilter, params: dict, column: str = "day") -> str:
    if dates.undated_only:
        return f"{column} IS NULL"
    if dates.start:
        params.update(date_from=dates.start, date_to=dates.end)
        return f"{column} >= %(date_from)s AND {column} < %(date_to)s"
    return ""


def after_day_desc(key: list | None, params: dict, day: str = "day", id_: str = "id") -> str:
    """Rows after `key` in the order: day descending (no day last), then ID ascending."""
    if key is None:
        return ""
    params.update(after_day=key[0] and date.fromisoformat(key[0]), after_id=key[1])
    if key[0] is None:
        return f"{day} IS NULL AND {id_} > %(after_id)s"
    return f"({day} < %(after_day)s OR ({day} = %(after_day)s AND {id_} > %(after_id)s) OR {day} IS NULL)"


CARD = "d.id, d.file_key, d.dataset, d.type_raw, d.type_norm, d.day, d.date_status"


def card(r: dict) -> dict:
    return {"document_id": make_id("document", r["id"]), "file_key": r["file_key"], "dataset": r["dataset"],
            "type_raw": r["type_raw"], "type": r["type_norm"], "date": iso(r["day"]), "date_status": r["date_status"]}


def value_item(r: dict) -> dict:
    return {"value_id": r["value_id"], "type": r["type"], "text": r["text"], "mentions": r["n"]}


def document_exists(doc_id: int) -> bool:
    return bool(query("SELECT 1 FROM z3_ref.documents WHERE id = %(id)s", {"id": doc_id}))


# --- Documents ------------------------------------------------------------------------------------

def d1(dataset=None, type=None, date_from=None, date_to=None, undated_only=False, cursor=None, limit=20) -> dict:
    dataset = rules.text_input(dataset, "dataset")
    doc_type = rules.normalize_text(rules.text_input(type, "type")) if type is not None else None
    if type is not None and doc_type is None:
        raise InvalidInput("type is empty after normalization")
    params = {"dataset": dataset, "type": doc_type, "limit": limit + 1}
    dates = rules.date_filter(date_from, date_to, undated_only)
    found = query(f"""
        SELECT {CARD} FROM z3_ref.documents d
        WHERE {where("d.dataset = %(dataset)s" if dataset is not None else "",
                     "d.type_norm = %(type)s" if doc_type is not None else "",
                     date_condition(dates, params, "d.day"), after_day_desc(cursor, params, "d.day", "d.id"))}
        ORDER BY d.day DESC NULLS LAST, d.id LIMIT %(limit)s""", params)
    result = page(found, limit, lambda r: [iso(r["day"]), r["id"]])
    result["items"] = [card(r) for r in result["items"]]
    return result


def d2(document_id, events_cursor=None, limit=20) -> dict:
    doc_id = parse_id(document_id, "document")
    found = query(f"""
        SELECT {CARD}, d.date_raw, left(d.full_text, 500) AS preview,
               coalesce(length(d.full_text) > 500, false) AS more
        FROM z3_ref.documents d WHERE d.id = %(id)s""", {"id": doc_id})
    if not found:
        return NOT_FOUND
    d = found[0]
    values = query("""
        SELECT value_id, type, text, n, count(*) OVER () AS total FROM z3_ref.document_values
        WHERE doc = %(id)s ORDER BY n DESC, value_id COLLATE "C" LIMIT 10""", {"id": doc_id})
    total = values[0]["total"] if values else 0
    events = query("""
        SELECT DISTINCT s.event_id AS id, e.headline FROM z1.event_sources s JOIN z1.events e ON e.source_id = s.event_id
        WHERE s.file_key = %(file_key)s AND s.event_id > %(after)s ORDER BY s.event_id LIMIT %(limit)s""",
                   {"file_key": d["file_key"], "after": events_cursor[0] if events_cursor else -2**63, "limit": limit + 1})
    events = page(events, limit, lambda e: [e["id"]])
    events["items"] = [{"event_id": make_id("event", e["id"]), "headline": e["headline"]} for e in events["items"]]
    return {"status": "ok", **card(d), "date_raw": d["date_raw"], "preview": d["preview"], "has_more_text": d["more"],
            "values": {"items": [value_item(v) for v in values], "has_more": total > 10,
                       "next_cursor": [values[-1]["n"], values[-1]["value_id"]] if total > 10 else None},
            "events": events}


def d3(document_id, cursor=None, limit=10) -> dict:
    doc_id = parse_id(document_id, "document")
    if not document_exists(doc_id):
        return NOT_FOUND
    params = {"id": doc_id, "limit": limit + 1}
    after = ""
    if cursor:
        params.update(missing=cursor[0], index=cursor[1] if cursor[1] is not None else 0, last=cursor[2])
        after = "(chunk_index IS NULL, coalesce(chunk_index, 0), source_id) > (%(missing)s, %(index)s, %(last)s)"
    found = query(f"""
        SELECT source_id, document_id, chunk_index, content, char_start, char_end, token_count
        FROM z1.chunks WHERE {where("document_id = %(id)s", after)}
        ORDER BY chunk_index IS NULL, chunk_index, source_id LIMIT %(limit)s""", params)
    result = page(found, limit, lambda c: [c["chunk_index"] is None, c["chunk_index"], c["source_id"]])
    result["items"] = [{"chunk_id": make_id("chunk", c["source_id"]), "document_id": make_id("document", c["document_id"]),
                        "chunk_index": c["chunk_index"], "content": c["content"], "char_start": c["char_start"],
                        "char_end": c["char_end"], "token_count": c["token_count"]} for c in result["items"]]
    return {"status": "ok", **result}


# --- Values ---------------------------------------------------------------------------------------

def v1(document_id, type=None, cursor=None, limit=20) -> dict:
    doc_id = parse_id(document_id, "document")
    value_type = rules.normalize_value_type(rules.text_input(type, "type")) if type is not None else None
    if type is not None and value_type is None:
        raise InvalidInput(f"type must be one of {', '.join(rules.VALUE_TYPES)}")
    if not document_exists(doc_id):
        return NOT_FOUND
    params = {"id": doc_id, "type": value_type, "limit": limit + 1}
    after = ""
    if cursor:
        params.update(n=cursor[0], v=cursor[1])
        after = """(n < %(n)s OR (n = %(n)s AND value_id COLLATE "C" > %(v)s))"""
    found = query(f"""
        SELECT value_id, type, text, n FROM z3_ref.document_values
        WHERE {where("doc = %(id)s", "type = %(type)s" if value_type else "", after)}
        ORDER BY n DESC, value_id COLLATE "C" LIMIT %(limit)s""", params)
    result = page(found, limit, lambda v: [v["n"], v["value_id"]])
    result["items"] = [value_item(v) for v in result["items"]]
    return {"status": "ok", "document_id": make_id("document", doc_id), **result}


def value_info(vid: str) -> dict | None:
    """A value exists when at least one existing document mentions it (stops at the first mention)."""
    found = query("""
        SELECT v.type, v.text FROM z3_ref.value_ids v
        WHERE v.value_id = %(vid)s AND EXISTS (
            SELECT 1 FROM z1.mentions m
            WHERE m.entity_type = v.entity_type AND m.value_raw = v.value_raw
              AND EXISTS (SELECT 1 FROM z3_ref.documents d WHERE d.id = m.raw_document_id))
        LIMIT 1""", {"vid": vid})
    return found[0] if found else None


def v2(value_id, dataset=None, date_from=None, date_to=None, undated_only=False, cursor=None, limit=20, skip=0) -> dict:
    vid = parse_value_id(value_id)
    dataset = rules.text_input(dataset, "dataset")
    dates = rules.date_filter(date_from, date_to, undated_only)
    value = value_info(vid)
    if value is None:
        return NOT_FOUND
    params = {"vid": vid, "dataset": dataset, "limit": limit + 1, "skip": skip}
    found = query(f"""
        SELECT {CARD}, v.n FROM z3_ref.document_values v JOIN z3_ref.documents d ON d.id = v.doc
        WHERE {where("v.value_id = %(vid)s", "d.dataset = %(dataset)s" if dataset is not None else "",
                     date_condition(dates, params, "d.day"), after_day_desc(cursor, params, "d.day", "d.id"))}
        ORDER BY d.day DESC NULLS LAST, d.id LIMIT %(limit)s OFFSET %(skip)s""", params)
    result = page(found, limit, lambda r: [iso(r["day"]), r["id"]])
    result["items"] = [{**card(r), "mentions": r["n"]} for r in result["items"]]
    return {"status": "ok", "value_id": vid, "type": value["type"], "text": value["text"], **result}


def v3(value_id) -> dict:
    vid = parse_value_id(value_id)
    value = value_info(vid)
    if value is None:
        return NOT_FOUND
    groups = query("""
        SELECT d.dataset, extract(year FROM d.day)::int AS year, count(*) AS docs, sum(v.n)::bigint AS mentions
        FROM z3_ref.document_values v JOIN z3_ref.documents d ON d.id = v.doc WHERE v.value_id = %(vid)s
        GROUP BY 1, 2 ORDER BY d.dataset COLLATE "C" NULLS LAST, year NULLS LAST""", {"vid": vid})
    return {"status": "ok", "value_id": vid, "type": value["type"], "text": value["text"],
            "documents": sum(g["docs"] for g in groups), "mentions": sum(g["mentions"] for g in groups),
            "groups": [{"dataset": g["dataset"], "year": g["year"], "documents": g["docs"]} for g in groups]}


# --- Calendar -------------------------------------------------------------------------------------

def event_card(e: dict) -> dict:
    return {"event_id": make_id("event", e["id"]), "headline": e["headline"], "type": e["type"],
            "start": iso(e["interval_start"]), "end": iso(e["end_day"]),
            "interval_status": e["interval_status"], "location": e["location"]}


def k1(mode, date_from=None, date_to=None, type=None, cursor=None, limit=20) -> dict:
    event_type = rules.text_input(type, "type")
    if mode not in ("range", "undated", "invalid_interval"):
        raise InvalidInput("mode must be range, undated or invalid_interval")
    if mode == "range":
        dates = rules.date_filter(date_from, date_to, max_days=31, required=True)
    elif date_from is not None or date_to is not None:
        raise InvalidInput(f"mode {mode} has no date filter")
    params = {"mode": mode, "type": event_type, "limit": limit + 1}
    type_condition = "type = %(type)s" if event_type is not None else ""
    if mode == "range":
        params.update(date_from=dates.start, date_to=dates.end)
        after = ""
        if cursor:
            params.update(after_day=date.fromisoformat(cursor[0]), after_id=cursor[1])
            after = "(interval_start, id) > (%(after_day)s, %(after_id)s)"
        sql = f"""SELECT * FROM z3_ref.events
                  WHERE {where("interval_status = 'valid'", "interval_start < %(date_to)s",
                               "end_exclusive > %(date_from)s", type_condition, after)}
                  ORDER BY interval_start, id LIMIT %(limit)s"""
        key = lambda e: [iso(e["interval_start"]), e["id"]]  # noqa: E731
    else:
        params["after_id"] = cursor[0] if cursor else -2**63
        sql = f"""SELECT * FROM z3_ref.events
                  WHERE {where("interval_status = %(mode)s", type_condition, "id > %(after_id)s")}
                  ORDER BY id LIMIT %(limit)s"""
        key = lambda e: [e["id"]]  # noqa: E731
    result = page(query(sql, params), limit, key)
    result["items"] = [event_card(e) for e in result["items"]]
    return result


def k2(event_id, participants_cursor=None, sources_cursor=None, limit=20) -> dict:
    eid = parse_id(event_id, "event")
    found = query("SELECT * FROM z3_ref.events WHERE id = %(id)s", {"id": eid})
    if not found:
        return NOT_FOUND
    e = found[0]
    participants = page(query("""
        SELECT source_id AS id, person_name, role FROM z1.event_participants
        WHERE event_id = %(id)s AND source_id > %(after)s ORDER BY source_id LIMIT %(limit)s""",
                              {"id": eid, "after": participants_cursor[0] if participants_cursor else -2**63,
                               "limit": limit + 1}), limit, lambda p: [p["id"]])
    participants["items"] = [{"participant_id": make_id("event_participant", p["id"]), "name": p["person_name"],
                              "role": p["role"]} for p in participants["items"]]
    sources = page(query("""
        SELECT s.source_id AS id, s.file_key, d.id AS doc
        FROM z1.event_sources s LEFT JOIN z3_ref.documents d ON d.file_key = s.file_key
        WHERE s.event_id = %(id)s AND s.source_id > %(after)s ORDER BY s.source_id LIMIT %(limit)s""",
                         {"id": eid, "after": sources_cursor[0] if sources_cursor else -2**63, "limit": limit + 1}),
                   limit, lambda s: [s["id"]])
    sources["items"] = [{"source_id": make_id("event_source", s["id"]), "file_key": s["file_key"],
                         "status": "resolved" if s["doc"] is not None else "unresolved",
                         "document_id": s["doc"] and make_id("document", s["doc"])} for s in sources["items"]]
    return {"status": "ok", **event_card(e), "start_raw": e["start_raw"], "end_raw": e["end_raw"],
            "narrative": e["narrative"], "participants": participants, "sources": sources}


# --- Finance --------------------------------------------------------------------------------------

def finance_conditions(dataset, date_from, date_to, undated_only, currency, category, params: dict) -> list[str]:
    dates = rules.date_filter(date_from, date_to, undated_only)
    exact = {"dataset": rules.text_input(dataset, "dataset"), "currency": rules.text_input(currency, "currency"),
             "category": rules.text_input(category, "category")}
    params.update(exact)
    return [f"{field} = %({field})s" for field, value in exact.items() if value is not None] + \
        [date_condition(dates, params)]


def f1(dataset=None, date_from=None, date_to=None, undated_only=False, currency=None, category=None,
       document_id=None, cursor=None, limit=20) -> dict:
    params = {"limit": limit + 1}
    conditions = finance_conditions(dataset, date_from, date_to, undated_only, currency, category, params)
    if document_id is not None:
        params["doc"] = parse_id(document_id, "document")
        if not document_exists(params["doc"]):
            return NOT_FOUND
        conditions.append("doc = %(doc)s")
    found = query(f"""
        SELECT *, round(amount, 2)::text AS amount_text FROM z3_ref.transactions
        WHERE {where(*conditions, after_day_desc(cursor, params))}
        ORDER BY day DESC NULLS LAST, id LIMIT %(limit)s""", params)
    result = page(found, limit, lambda t: [iso(t["day"]), t["id"]])
    result["items"] = [{
        "transaction_id": make_id("transaction", t["id"]), "dataset": t["dataset"], "date": iso(t["day"]),
        "date_status": t["date_status"], "amount": t["amount_text"], "currency": t["currency"],
        "merchant": t["merchant"], "category": t["category"], "file_key": t["file_key"],
        "document_id": t["doc"] and make_id("document", t["doc"]),
        "link_status": "resolved" if t["doc"] is not None else "unresolved",
    } for t in result["items"]]
    return result


def f2(dataset=None, date_from=None, date_to=None, undated_only=False, currency=None, category=None) -> dict:
    params = {}
    conditions = finance_conditions(dataset, date_from, date_to, undated_only, currency, category, params)
    groups = query(f"""
        SELECT dataset, month, currency, category, count(*) AS transactions, count(amount) AS known,
               round(sum(amount), 2)::text AS total
        FROM z3_ref.transactions WHERE {where(*conditions)}
        GROUP BY dataset, month, currency, category
        ORDER BY dataset COLLATE "C" NULLS LAST, month NULLS LAST, currency COLLATE "C" NULLS LAST,
                 category COLLATE "C" NULLS LAST""", params)
    return {"groups": [{
        "dataset": g["dataset"], "month": g["month"], "currency": g["currency"], "category": g["category"],
        "transactions": g["transactions"], "known_amounts": g["known"],
        "missing_amounts": g["transactions"] - g["known"], "sum": g["total"],
    } for g in groups]}


OPERATIONS = {"D1": d1, "D2": d2, "D3": d3, "V1": v1, "V2": v2, "V3": v3, "K1": k1, "K2": k2, "F1": f1, "F2": f2}


if __name__ == "__main__":
    if sys.argv[1:] != ["prepare"]:
        raise SystemExit("usage: python -m z3.sql_ops prepare")
    prepare()
