"""Correctness checks (assignment, section 7).

    python -m z3.check select   # choose test and benchmark IDs from the Z1 data -> tests/cases.json
    python -m z3.check sql      # every case: MongoDB vs independent SQL  -> results/sql_check.json
    python -m z3.check refs     # references between MongoDB collections  -> results/reference_check.json

`select` needs `python -m z3.sql_ops prepare` first. It picks IDs by data and cardinality with
deterministic queries (ties broken by ID), so running it again gives the same file.
`sql` runs each case in MongoDB (z3.ops) and PostgreSQL (z3.sql_ops), page by page, following
each system's own cursor, and compares the whole JSON of every page; the MongoDB cursor must
encode the same sort key as SQL's. A case read to the end is also compared with the whole list
from one SQL query, which shows that no item was skipped or repeated across pages.
"""

from __future__ import annotations

import base64
import json
import sys
import time
from collections import Counter
from datetime import timedelta

from z3 import ops, sql_ops
from z3.db import mongo_db
from z3.rules import InvalidInput, normalize_text
from z3.source import PROJECT_ROOT

CASES_PATH = PROJECT_ROOT / "tests" / "cases.json"
RESULTS = PROJECT_ROOT / "results"
EMPTY_PERIOD = {"date_from": "1900-01-01", "date_to": "1900-01-02"}  # inside the window, no records


# --- Test ID selection ----------------------------------------------------------------------------

def select() -> None:
    q = sql_ops.query
    run = sql_ops.connection().execute
    run("SET work_mem = '256MB'")
    run("CREATE TEMP TABLE dv AS SELECT doc, value_id, n FROM z3_ref.document_values")
    run("CREATE INDEX ON dv (doc)")
    run("CREATE INDEX ON dv (value_id)")
    run("CREATE TEMP TABLE vc AS SELECT value_id, count(*) AS docs FROM dv GROUP BY value_id")
    # D2/D3 cases avoid documents whose text or chunks Z1 quarantined (U+0000).
    run("CREATE TEMP TABLE excluded AS SELECT source_id AS doc FROM z3_ref.quarantined_documents "
        "UNION SELECT document_id FROM z3_ref.quarantined_chunks")
    run("ANALYZE dv")
    run("ANALYZE vc")

    cases = []

    def add(name, op, params, covers, pages=1, **extra):
        cases.append({"name": name, "op": op, "params": params, "pages": pages, "covers": covers, **extra})

    def first(sql, params=None):
        found = q(sql, params)
        if not found:
            raise RuntimeError(f"No data for test selection: {sql}")
        return found[0]

    not_excluded = "NOT IN (SELECT doc FROM excluded)"

    # Documents
    many_values = first(f"SELECT doc, count(*) AS c FROM dv WHERE doc {not_excluded} GROUP BY doc ORDER BY c DESC, doc LIMIT 1")
    some_values = first(f"""SELECT doc, count(*) AS c FROM dv WHERE doc {not_excluded} GROUP BY doc
                            HAVING count(*) BETWEEN 31 AND 59 AND count(*) % 10 <> 0 ORDER BY doc LIMIT 1""")
    bare = first(f"""SELECT id FROM z3_ref.documents d WHERE date_status = 'missing' AND id {not_excluded}
                     AND NOT EXISTS (SELECT 1 FROM dv WHERE dv.doc = d.id) ORDER BY id LIMIT 1""")
    many_events = first(f"""SELECT d.id, count(DISTINCT s.event_id) AS c FROM z1.event_sources s
                            JOIN z3_ref.documents d ON d.file_key = s.file_key WHERE d.id {not_excluded}
                            GROUP BY d.id ORDER BY c DESC, d.id LIMIT 1""")
    many_chunks = first(f"""SELECT document_id AS id, count(*) AS c FROM z1.chunks WHERE document_id {not_excluded}
                            GROUP BY document_id ORDER BY c DESC, document_id LIMIT 1""")
    missing_doc = f"document:{first('SELECT max(id) + 1 AS id FROM z3_ref.documents')['id']}"
    doc = lambda i: f"document:{i}"  # noqa: E731

    add("d2_many_values", "D2", {"document_id": doc(many_values["doc"])}, f"document with the most values ({many_values['c']})")
    add("d2_v1_many_values", "D2+V1", {"document_id": doc(many_values["doc"])},
        "D2 preview continued by V1 to the end, largest document")
    add("d2_v1_some_values", "D2+V1", {"document_id": doc(some_values["doc"])},
        f"D2 preview continued by V1, {some_values['c']} values, last page incomplete")
    add("d2_bare", "D2", {"document_id": doc(bare["id"])}, "document without values and without a date")
    add("d2_many_events", "D2", {"document_id": doc(many_events["id"])},
        f"document with the most related events ({many_events['c']}), all event pages", pages="all", list="events")
    add("d2_missing", "D2", {"document_id": missing_doc}, "nonexistent document ID")
    add("d2_bad_id", "D2", {"document_id": "doc:1"}, "malformed ID (input error)")
    add("d3_many_chunks", "D3", {"document_id": doc(many_chunks["id"])},
        f"document with the most chunks ({many_chunks['c']}), all pages", pages="all")
    add("d3_some_values", "D3", {"document_id": doc(some_values["doc"])}, "ordinary document, all chunk pages", pages="all")
    add("d3_missing", "D3", {"document_id": missing_doc}, "nonexistent document ID")
    add("v1_many_values", "V1", {"document_id": doc(many_values["doc"])}, "all values of the largest document", pages="all")
    add("v1_type", "V1", {"document_id": doc(many_values["doc"]), "type": " Person "}, "type filter, normalized input", pages="all")
    add("v1_missing", "V1", {"document_id": missing_doc}, "nonexistent document ID")
    add("v1_bad_type", "V1", {"document_id": doc(many_values["doc"]), "type": "date"}, "unsupported value type (input error)")

    # D1
    busy = first("""SELECT dataset, day, count(*) AS c FROM z3_ref.documents WHERE day IS NOT NULL GROUP BY dataset, day
                    HAVING count(*) BETWEEN 41 AND 200 AND count(*) % 20 <> 0 ORDER BY c DESC, dataset, day LIMIT 1""")
    undated = first("""SELECT dataset, count(*) AS c FROM z3_ref.documents WHERE day IS NULL GROUP BY dataset
                       HAVING count(*) > 20 ORDER BY c, dataset LIMIT 1""")
    top_type = first("""SELECT type_norm, count(*) AS c FROM z3_ref.documents WHERE type_norm IS NOT NULL
                        GROUP BY type_norm ORDER BY c DESC, type_norm LIMIT 1""")["type_norm"]
    typed = f"  {top_type.upper()} " if normalize_text(top_type.upper()) == top_type else top_type
    day = busy["day"]
    add("d1_same_day", "D1", {"dataset": busy["dataset"], "date_from": day.isoformat(),
                              "date_to": (day + timedelta(days=1)).isoformat()},
        f"{busy['c']} documents with the same date: ties, last page incomplete", pages="all")
    add("d1_undated", "D1", {"dataset": undated["dataset"], "undated_only": True},
        f"documents without a usable date ({undated['c']})", pages="all")
    add("d1_type", "D1", {"type": typed}, "type filter written in another case and spacing", pages=2)
    add("d1_all", "D1", {}, "no filter: newest documents first", pages=2)
    add("d1_empty", "D1", {"dataset": busy["dataset"], **EMPTY_PERIOD}, "empty result")
    add("d1_half_period", "D1", {"date_from": "2009-01-01"}, "period without its end (input error)")

    # V2, V3
    smallest = first('SELECT value_id FROM vc ORDER BY docs, value_id COLLATE "C" LIMIT 1')["value_id"]
    largest = first('SELECT value_id, docs FROM vc ORDER BY docs DESC, value_id COLLATE "C" LIMIT 1')
    multi = first("""SELECT value_id, docs FROM vc WHERE docs BETWEEN 41 AND 99 AND docs % 20 <> 0
                     ORDER BY value_id COLLATE "C" LIMIT 1""")
    group = first("""SELECT d.dataset, extract(year FROM d.day)::int AS year, count(*) AS c
                     FROM dv JOIN z3_ref.documents d ON d.id = dv.doc WHERE dv.value_id = %(v)s AND d.day IS NOT NULL
                     GROUP BY 1, 2 ORDER BY c DESC, 1, 2 LIMIT 1""", {"v": largest["value_id"]})
    missing_value = "value:" + "0" * 20
    if q("SELECT 1 FROM vc WHERE value_id = %(v)s", {"v": missing_value}) or largest["docs"] < 10_020:
        raise RuntimeError("Unexpected data for the value cases")
    year = {"date_from": f"{group['year']}-01-01", "date_to": f"{group['year'] + 1}-01-01"}
    add("v2_smallest", "V2", {"value_id": smallest}, "smallest value history (1 document)", pages="all")
    add("v2_multi_page", "V2", {"value_id": multi["value_id"]},
        f"history of {multi['docs']} documents read to the end", pages="all")
    add("v2_largest_deep", "V2", {"value_id": largest["value_id"]},
        f"largest history ({largest['docs']} documents): pages 500-501, after 10,000 documents", pages=2, deep_page=501)
    add("v2_largest_filtered", "V2", {"value_id": largest["value_id"], "dataset": group["dataset"], **year},
        "largest history with dataset and year", pages=2)
    add("v2_largest_undated", "V2", {"value_id": largest["value_id"], "undated_only": True},
        "largest history, documents without a date", pages=2)
    add("v2_empty", "V2", {"value_id": largest["value_id"], **EMPTY_PERIOD}, "empty result")
    add("v2_missing", "V2", {"value_id": missing_value}, "nonexistent value ID")
    add("v3_smallest", "V3", {"value_id": smallest}, "summary of the smallest history")
    add("v3_multi_page", "V3", {"value_id": multi["value_id"]}, "summary of a medium history")
    add("v3_largest", "V3", {"value_id": largest["value_id"]}, "exact summary of the largest history")
    add("v3_missing", "V3", {"value_id": missing_value}, "nonexistent value ID")

    # K1, K2
    events = q("SELECT id, type, interval_status, interval_start, end_exclusive FROM z3_ref.events ORDER BY id")
    valid = [e for e in events if e["interval_status"] == "valid"]
    length = lambda e: (e["end_exclusive"] - e["interval_start"]).days  # noqa: E731
    one_day = next(e for e in valid if length(e) == 1)
    longest = max(valid, key=lambda e: (length(e), -e["id"]))
    starts = sorted({e["interval_start"] for e in valid})
    overlap = lambda s: [e for e in valid if e["interval_start"] < s + timedelta(31) and e["end_exclusive"] > s]  # noqa: E731
    busiest = max(starts, key=lambda s: (len(overlap(s)), -s.toordinal()))
    busiest_type = Counter(e["type"] for e in overlap(busiest) if e["type"]).most_common(1)[0][0]
    period = lambda a, b: {"date_from": a.isoformat(), "date_to": b.isoformat()}  # noqa: E731
    s, end = longest["interval_start"], longest["end_exclusive"]
    add("k1_one_day", "K1", {"mode": "range", **period(one_day["interval_start"], one_day["interval_start"] + timedelta(1))},
        f"one-day event:{one_day['id']}", pages="all")
    add("k1_multi_day_inside", "K1", {"mode": "range", **period(s + timedelta(1), s + timedelta(2))},
        f"longest event:{longest['id']} ({length(longest)} days) overlaps a day after its start", pages="all")
    add("k1_boundary_before", "K1", {"mode": "range", **period(s - timedelta(1), s)},
        f"period ends where event:{longest['id']} starts (excluded)", pages="all")
    add("k1_boundary_after", "K1", {"mode": "range", **period(end, end + timedelta(1))},
        f"period starts the day after event:{longest['id']} ends (excluded)", pages="all")
    add("k1_last_day", "K1", {"mode": "range", **period(end - timedelta(1), end)},
        f"period is the last day of event:{longest['id']} (included)", pages="all")
    add("k1_busiest", "K1", {"mode": "range", **period(busiest, busiest + timedelta(31))},
        f"31-day period with the most events ({len(overlap(busiest))})", pages="all")
    add("k1_busiest_type", "K1", {"mode": "range", "type": busiest_type, **period(busiest, busiest + timedelta(31))},
        "the same period with a type filter", pages="all")
    add("k1_empty", "K1", {"mode": "range", **EMPTY_PERIOD}, "empty result")
    add("k1_undated", "K1", {"mode": "undated"}, "events without a usable start", pages="all")
    add("k1_invalid_interval", "K1", {"mode": "invalid_interval"},
        "invalid intervals: none in the source (also covered by the synthetic test)", pages="all")
    add("k1_too_long", "K1", {"mode": "range", "date_from": "2005-01-01", "date_to": "2005-02-02"},
        "period over 31 days (input error)")
    most_sources = first("SELECT event_id, count(*) AS c FROM z1.event_sources GROUP BY 1 ORDER BY c DESC, 1 LIMIT 1")
    most_people = first("SELECT event_id, count(*) AS c FROM z1.event_participants GROUP BY 1 ORDER BY c DESC, 1 LIMIT 1")
    unresolved = first("""SELECT s.event_id FROM z1.event_sources s WHERE NOT EXISTS
                          (SELECT 1 FROM z3_ref.documents d WHERE d.file_key = s.file_key) ORDER BY s.event_id LIMIT 1""")
    add("k2_most_sources", "K2", {"event_id": f"event:{most_sources['event_id']}"},
        f"event with the most sources ({most_sources['c']}), all source pages", pages="all", list="sources")
    add("k2_most_participants", "K2", {"event_id": f"event:{most_people['event_id']}"},
        f"event with the most participants ({most_people['c']}), all pages", pages="all", list="participants")
    add("k2_unresolved_source", "K2", {"event_id": f"event:{unresolved['event_id']}"},
        "event with a source that matches no document", pages="all", list="sources")
    add("k2_missing", "K2", {"event_id": f"event:{events[-1]['id'] + 1}"}, "nonexistent event ID")

    # F1, F2
    most_tx = first("SELECT doc, count(*) AS c FROM z3_ref.transactions WHERE doc IS NOT NULL GROUP BY doc ORDER BY c DESC, doc LIMIT 1")
    add("f1_document", "F1", {"document_id": doc(most_tx["doc"])},
        f"document with the most transactions ({most_tx['c']}), all pages", pages="all")
    for label, condition in (("zero", "amount = 0"), ("negative", "amount < 0"), ("missing", "amount IS NULL")):
        found = first(f"SELECT min(doc) AS doc FROM z3_ref.transactions WHERE {condition} AND doc IS NOT NULL")
        add(f"f1_{label}_amount", "F1", {"document_id": doc(found["doc"])}, f"transactions with a {label} amount", pages="all")
    tx_year = first("""SELECT extract(year FROM day)::int AS year FROM z3_ref.transactions WHERE day IS NOT NULL
                       GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1""")["year"]
    currency = first("SELECT currency FROM z3_ref.transactions WHERE currency IS NOT NULL GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1")["currency"]
    tx_undated = first("SELECT dataset FROM z3_ref.transactions WHERE day IS NULL GROUP BY 1 ORDER BY count(*) DESC, 1 LIMIT 1")["dataset"]
    busy_year = {"date_from": f"{tx_year}-01-01", "date_to": f"{tx_year + 1}-01-01"}
    add("f1_year_currency", "F1", {**busy_year, "currency": currency}, "busiest year in the main currency", pages=2)
    add("f1_undated", "F1", {"dataset": tx_undated, "undated_only": True}, "transactions without a usable date", pages="all")
    add("f1_all", "F1", {}, "no filter", pages=2)
    add("f1_empty", "F1", EMPTY_PERIOD, "empty result")
    add("f1_missing_document", "F1", {"document_id": missing_doc}, "nonexistent document ID")
    add("f2_all", "F2", {}, "all groups: exact sums against the source rows")
    add("f2_year_currency", "F2", {**busy_year, "currency": currency}, "busiest year in the main currency")
    add("f2_undated", "F2", {"undated_only": True}, "groups of transactions without a date (month missing)")
    add("f2_empty", "F2", EMPTY_PERIOD, "empty result")

    # Benchmark cases (section 8): a common and a large case of D2 and V2, and a V2 page after
    # 10,000 documents. "Common" V2 is the value an analyst typically reaches from a document's value
    # list: half of all (document, value) pairs belong to values with at least this many documents.
    median_values = first("""SELECT percentile_disc(0.5) WITHIN GROUP (ORDER BY c) AS c
                             FROM (SELECT count(*) AS c FROM dv GROUP BY doc) counts""")["c"]
    common_doc = first(f"""SELECT doc FROM dv WHERE doc {not_excluded} GROUP BY doc HAVING count(*) = %(c)s
                           ORDER BY doc LIMIT 1""", {"c": median_values})["doc"]
    weighted = first("""SELECT docs FROM (SELECT docs, sum(docs) OVER (ORDER BY docs) AS below,
                                                 sum(docs) OVER () AS total FROM vc) running
                        WHERE below * 2 >= total ORDER BY docs LIMIT 1""")["docs"]
    common_value = first('SELECT value_id FROM vc WHERE docs = %(d)s ORDER BY value_id COLLATE "C" LIMIT 1',
                         {"d": weighted})["value_id"]
    benchmark = [
        {"name": "d2_common", "op": "D2", "params": {"document_id": doc(common_doc)},
         "covers": f"document with the median number of values ({median_values})"},
        {"name": "d2_large", "op": "D2", "params": {"document_id": doc(many_values["doc"])},
         "covers": f"document with the most values ({many_values['c']})"},
        {"name": "v2_common", "op": "V2", "params": {"value_id": common_value},
         "covers": f"value with {weighted} documents: the median for a value opened from a document"},
        {"name": "v2_large", "op": "V2", "params": {"value_id": largest["value_id"]},
         "covers": f"most frequent value ({largest['docs']} documents), first page"},
        {"name": "v2_large_deep", "op": "V2", "params": {"value_id": largest["value_id"]}, "after_documents": 10_000,
         "covers": "most frequent value, the page after 10,000 documents"},
    ]

    CASES_PATH.write_text(json.dumps({"snapshot": ops.snapshot(), "selection": "python -m z3.check select",
                                      "cases": cases, "benchmark": benchmark}, indent=2, default=str) + "\n",
                          encoding="utf-8")
    print(f"{len(cases)} check cases and {len(benchmark)} benchmark cases written to "
          f"{CASES_PATH.relative_to(PROJECT_ROOT)}")


# --- MongoDB vs SQL -------------------------------------------------------------------------------

def jsonable(value):
    return json.loads(json.dumps(value, default=str))


def run(function, params: dict) -> dict:
    try:
        return jsonable(function(**params))
    except InvalidInput:
        return {"status": "error"}


def logical(value):
    """A MongoDB result with every cursor replaced by the sort key it encodes."""
    if isinstance(value, dict):
        return {k: json.loads(base64.urlsafe_b64decode(v))["after"] if k == "next_cursor" and isinstance(v, str)
                else logical(v) for k, v in value.items()}
    if isinstance(value, list):
        return [logical(v) for v in value]
    return value


def first_difference(mongo, sql, path="") -> str:
    if isinstance(mongo, dict) and isinstance(sql, dict):
        for key in sorted(set(mongo) | set(sql)):
            if mongo.get(key) != sql.get(key):
                return first_difference(mongo.get(key), sql.get(key), f"{path}.{key}")
    if isinstance(mongo, list) and isinstance(sql, list) and len(mongo) == len(sql):
        for i, (m, s) in enumerate(zip(mongo, sql)):
            if m != s:
                return first_difference(m, s, f"{path}[{i}]")
    return f"{path or '.'}: MongoDB {str(mongo)[:200]} | SQL {str(sql)[:200]}"


def check_case(case: dict) -> dict:
    op, params, name = case["op"], case["params"], case.get("list")
    result = {"name": case["name"], "op": op, "pages": 0, "items": 0, "ok": True}
    if op == "D2+V1":
        return check_continuity(case, result)
    mongo_op, sql_op = ops.OPERATIONS[op], sql_ops.OPERATIONS[op]
    param = f"{name}_cursor" if name else "cursor"
    listing = (lambda r: r.get(name) or {}) if name else (lambda r: r)
    mongo_cursor = sql_cursor = None
    page_no, extra, collected = 0, {}, []
    if case.get("deep_page"):
        # MongoDB follows its cursors to the page before the deep page; SQL starts there with OFFSET.
        page_no = case["deep_page"] - 2
        for _ in range(page_no):
            mongo_cursor = mongo_op(**params, **({param: mongo_cursor} if mongo_cursor else {}))["next_cursor"]
        extra = {"skip": page_no * 20}
    while True:
        page_no += 1
        raw = run(mongo_op, {**params, **({param: mongo_cursor} if mongo_cursor else {})})
        mongo = logical(raw)
        sql = run(sql_op, {**params, **({param: sql_cursor} if sql_cursor else {}), **extra})
        extra = {}
        result["pages"] += 1
        if mongo != sql:
            return {**result, "ok": False, "page": page_no, "difference": first_difference(mongo, sql)}
        items = listing(mongo).get("items", mongo.get("groups", []))
        result["items"] += len(items)
        collected += items
        mongo_cursor, sql_cursor = listing(raw).get("next_cursor"), listing(sql).get("next_cursor")
        if not sql_cursor or (case["pages"] != "all" and result["pages"] >= case["pages"]):
            break
    if case["pages"] == "all" and not case.get("deep_page"):
        whole = run(sql_op, {**params, "limit": 10**9})
        ids = [next(iter(item.values())) for item in collected]
        if listing(whole).get("items", []) != collected or len(ids) != len(set(ids)):
            return {**result, "ok": False, "difference": "pages joined differ from the whole SQL list"}
        result["whole_list"] = True
    return result


def check_continuity(case: dict, result: dict) -> dict:
    """D2 shows the first 10 values; V1 from D2's cursor must continue without a gap or repeat."""
    document_id = case["params"]["document_id"]
    first = ops.d2(document_id)
    items, cursor, pages = list(first["values"]["items"]), first["values"]["next_cursor"], 1
    while cursor:
        following = ops.v1(document_id, cursor=cursor)
        items += following["items"]
        cursor, pages = following["next_cursor"], pages + 1
    whole = run(sql_ops.v1, {"document_id": document_id, "limit": 10**9})["items"]
    ids = [item["value_id"] for item in items]
    ok = jsonable(items) == whole and len(ids) == len(set(ids))
    return {**result, "pages": pages, "items": len(items), "ok": ok, "whole_list": True,
            **({} if ok else {"difference": "D2 + V1 pages differ from all values of the document"})}


def check_sql() -> None:
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    if cases["snapshot"] != ops.snapshot():
        raise SystemExit("tests/cases.json was selected for another snapshot; run python -m z3.check select")
    results, started = [], time.perf_counter()
    for case in cases["cases"]:
        t = time.perf_counter()
        result = check_case(case)
        result["seconds"] = round(time.perf_counter() - t, 2)
        results.append(result)
        status = "ok  " if result["ok"] else "FAIL"
        print(f"{status} {case['name']:24} {result['pages']:>4} pages {result['items']:>6} items  "
              f"{result.get('difference', '')}", flush=True)
    failed = [r["name"] for r in results if not r["ok"]]
    summary = {"snapshot": cases["snapshot"], "cases": len(results), "failed": failed,
               "seconds": round(time.perf_counter() - started, 1), "results": results}
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "sql_check.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"{len(results) - len(failed)}/{len(results)} cases match")
    if failed:
        raise SystemExit(1)


# --- References between collections ---------------------------------------------------------------

def check_refs() -> None:
    """Every reference between MongoDB collections points to an existing record and agrees with it."""
    db = mongo_db()
    problems = Counter()
    file_keys = {d["file_key"]: d["_id"] for d in db.documents.find({}, {"file_key": 1})}
    docs = set(file_keys.values())
    values = {v["_id"]: v for v in db["values"].find({}, {"type": 1, "text": 1, "docs": 1, "mentions": 1})}
    event_ids = {e["_id"] for e in db.events.find({}, {"_id": 1})}

    def link(name, doc, file_key, status):
        """A record linked to a document by file_key: resolved exactly when the file_key exists."""
        if status == "resolved":
            problems[f"{name}: resolved document missing or with another file_key"] += file_keys.get(file_key) != doc
        else:
            problems[f"{name}: unresolved but the file_key exists"] += file_key in file_keys or doc is not None

    texts = {t["_id"] for t in db.document_texts.find({}, {"_id": 1})}
    problems["document_texts: not the same IDs as documents"] = len(texts ^ docs)

    value_docs, value_mentions, doc_events = Counter(), Counter(), set()
    for d in db.documents.find({}, {"values": 1, "value_count": 1, "events.id": 1, "event_count": 1}):
        problems["documents: value_count differs from values"] += d["value_count"] != len(d["values"])
        problems["documents: event_count differs from events"] += d["event_count"] != len(d["events"])
        for v in d["values"]:
            known = values.get(v["v"])
            problems["documents.values: value missing or with other type/text"] += (
                known is None or (known["type"], known["text"]) != (v["t"], v["x"]))
            value_docs[v["v"]] += 1
            value_mentions[v["v"]] += v["n"]
        for e in d["events"]:
            problems["documents.events: event missing"] += e["id"] not in event_ids
            doc_events.add((d["_id"], e["id"]))
    for vid, v in values.items():
        problems["values: docs/mentions differ from the documents"] += (v["docs"], v["mentions"]) != (value_docs[vid], value_mentions[vid])

    confirmed = Counter()
    for m in db.mentions.find({}, {"doc": 1, "value_id": 1, "link": 1}):
        if m["link"] == "confirmed":
            problems["mentions: confirmed but document or value missing"] += m["doc"] not in docs or m["value_id"] not in values
            confirmed[m["value_id"]] += 1
        elif m["link"] == "document_not_found":
            problems["mentions: document_not_found but the document exists"] += m["doc"] in docs
    problems["values: mentions differ from confirmed mentions"] = sum(
        v["mentions"] != confirmed[vid] for vid, v in values.items())

    problems["chunks: document missing"] = sum(c["doc"] not in docs for c in db.chunks.find({}, {"doc": 1}))

    source_events = set()
    for e in db.events.find({}, {"sources": 1}):
        for s in e["sources"]:
            link("events.sources", s["doc"], s["file_key"], s["status"])
            if s["doc"] is not None:
                source_events.add((s["doc"], e["_id"]))
    problems["documents.events differ from resolved event sources"] = len(doc_events ^ source_events)

    for t in db.transactions.find({}, {"doc": 1, "file_key": 1, "link": 1}):
        link("transactions", t["doc"], t["file_key"], t["link"])
    for r in db.communication_records.find({}, {"doc": 1, "file_key": 1, "link": 1}):
        link("communication_records", r["doc"], r["file_key"], r["link"])

    problems = {k: int(v) for k, v in sorted(problems.items())}
    for check, count in problems.items():
        print(f"{'ok  ' if count == 0 else 'FAIL'} {check}: {count}")
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "reference_check.json").write_text(json.dumps(
        {"snapshot": ops.snapshot(), "problems": problems}, indent=2) + "\n", encoding="utf-8")
    if any(problems.values()):
        raise SystemExit(1)


COMMANDS = {"select": select, "sql": check_sql, "refs": check_refs}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise SystemExit(f"usage: python -m z3.check {{{','.join(COMMANDS)}}}")
    COMMANDS[sys.argv[1]]()
