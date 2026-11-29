"""Benchmark of D2 and V2: MongoDB (z3.ops) against SQL over Z1 (z3.sql_ops) (assignment, section 8).

    python -m z3.bench      # -> results/benchmark.json and results/plans/

The cases come from tests/cases.json ("benchmark"), chosen by `python -m z3.check select` before
any measurement. For every case:
  1. One first run per system, recorded separately (the cache state is not controlled).
     Its whole results are compared: the measurement stops if MongoDB and SQL differ.
  2. Ten measured runs per system, one request at a time, alternating which system goes first.
     A run is timed from passing the parameters to the complete response built in the client,
     including every database command and reading every row. Same timeout in both systems.
  3. Outside the timing: database commands per request, response bytes (compact JSON),
     SQL EXPLAIN (ANALYZE, BUFFERS) and MongoDB explain("executionStats") of every command.
The deep V2 page is read with a prepared cursor. Preparing it means following the cursors from the
first page, as an analyst would; it is timed separately from reading the page.
Before measuring, PostgreSQL statistics are refreshed. Environment, import and preparation times
and data and index sizes are recorded separately from the reading times.
"""

from __future__ import annotations

import json
import platform
import statistics
import subprocess
import sys
import time
from importlib.metadata import version

import psycopg
import pymongo
from pymongo import monitoring
from pymongo.errors import PyMongoError

from z3 import ops, sql_ops
from z3.check import CASES_PATH, RESULTS, jsonable, logical
from z3.db import mongo_db
from z3.source import load_manifest

RUNS = 10
TIMEOUT_S = 30
SYSTEMS = ("mongodb", "postgresql")
PLANS = RESULTS / "plans"


# --- Running one request --------------------------------------------------------------------------

class CommandLog(monitoring.CommandListener):
    """Every command the MongoDB client sends."""

    def __init__(self):
        self.commands = []

    def started(self, event):
        self.commands.append(event.command)

    def succeeded(self, event):
        pass

    def failed(self, event):
        pass


MONGO_LOG = CommandLog()
SQL_LOG = []
_sql_query = sql_ops.query


def logged_query(sql, params=None):
    SQL_LOG.append((sql, params))
    return _sql_query(sql, params)


def setup() -> None:
    """MongoDB client with the command log, SQL with the statement log, the same timeout in both."""
    db = mongo_db(event_listeners=[MONGO_LOG])
    ops.db = lambda: db
    ops.build.cache_clear()
    ops.build()                      # the build record is application configuration, read once
    sql_ops.query = logged_query
    print("ANALYZE (current PostgreSQL statistics) ...", flush=True)
    sql_ops.connection().execute("ANALYZE")
    sql_ops.connection().execute(f"SET statement_timeout = '{TIMEOUT_S}s'")


def run(system: str, case: dict, cursor=None) -> dict:
    """One request: seconds (None on timeout), the response and the commands it sent."""
    params = {**case["params"], **({"cursor": cursor} if cursor is not None else {})}
    log = MONGO_LOG.commands if system == "mongodb" else SQL_LOG
    log.clear()
    started = time.perf_counter()
    try:
        if system == "mongodb":
            with pymongo.timeout(TIMEOUT_S):
                response = ops.OPERATIONS[case["op"]](**params)
        else:
            response = sql_ops.OPERATIONS[case["op"]](**params)
    except (PyMongoError, psycopg.errors.QueryCanceled) as error:
        if isinstance(error, PyMongoError) and not error.timeout:
            raise
        return {"seconds": None, "response": None, "commands": list(log)}
    return {"seconds": time.perf_counter() - started, "response": response, "commands": list(log)}


def size(response) -> int:
    return len(json.dumps(response, default=str, ensure_ascii=False, separators=(",", ":")).encode())


def ms(seconds) -> float | None:
    return None if seconds is None else round(seconds * 1000, 2)


# --- Deep page cursor -----------------------------------------------------------------------------

def prepare_cursors(case: dict) -> tuple[dict, dict]:
    """Follow the cursors from the first page to the page after `after_documents` documents."""
    pages = case["after_documents"] // 20
    cursors, preparation = {}, {}
    for system in SYSTEMS:
        cursor, started = None, time.perf_counter()
        for _ in range(pages):
            result = run(system, case, cursor)
            if result["seconds"] is None:
                raise SystemExit(f"Timeout while preparing the deep cursor in {system}")
            cursor = result["response"]["next_cursor"]
        cursors[system] = cursor
        preparation[system] = {"pages_read": pages, "total_ms": ms(time.perf_counter() - started)}
    same = logical({"next_cursor": cursors["mongodb"]})["next_cursor"] == cursors["postgresql"]
    if not same:
        raise SystemExit("The deep cursors of MongoDB and SQL mark different boundaries")
    preparation["same_boundary"] = cursors["postgresql"]
    return cursors, preparation


# --- Plans ----------------------------------------------------------------------------------------

def walk(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk(item)


def mongo_plans(commands: list, db) -> tuple[list, list]:
    """explain("executionStats") of every command; a summary of each."""
    full, summary = [], []
    for command in commands:
        command = {k: v for k, v in command.items() if not k.startswith("$") and k != "lsid"}
        explained = db.command({"explain": command, "verbosity": "executionStats"})
        full.append(explained)
        stats = next((d["executionStats"] for d in walk(explained) if "executionStats" in d), {})
        plan = next((d["winningPlan"] for d in walk(explained) if "winningPlan" in d), {})
        summary.append({
            "command": next(iter(command)), "collection": command[next(iter(command))],
            "stages": [d["stage"] + (f" ({d['indexName']})" if "indexName" in d else "")
                       for d in walk(plan) if "stage" in d],
            "returned": stats.get("nReturned"), "keys_examined": stats.get("totalKeysExamined"),
            "documents_examined": stats.get("totalDocsExamined"), "server_ms": stats.get("executionTimeMillis")})
    return full, summary


def sql_plans(statements: list) -> tuple[list, list]:
    """EXPLAIN (ANALYZE, BUFFERS) of every statement; a summary of each."""
    full, summary = [], []
    with psycopg.ClientCursor(sql_ops.connection()) as cursor:
        for sql, params in statements:
            lines = [row[0] for row in cursor.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql, params).fetchall()]
            full.append(cursor.mogrify(sql, params) + "\n\n" + "\n".join(lines))
            summary.append({
                "nodes": [line.strip().removeprefix("->").strip().split("  (cost=")[0]
                          + " rows=" + line.split(" rows=")[2].split()[0]
                          for line in lines if "(cost=" in line and "actual time" in line],
                "server_ms": next((float(line.split()[2]) for line in lines if line.startswith("Execution Time")), None)})
    return full, summary


def save_plans(case: dict, cursors: dict) -> dict:
    """Run each system once more (untimed), explain every command it sent and save the plans."""
    PLANS.mkdir(parents=True, exist_ok=True)
    db = ops.db()
    commands = run("mongodb", case, cursors.get("mongodb"))["commands"]
    statements = run("postgresql", case, cursors.get("postgresql"))["commands"]
    mongo_full, mongo_summary = mongo_plans(commands, db)
    sql_full, sql_summary = sql_plans(statements)
    (PLANS / f"{case['name']}.mongodb.json").write_text(
        json.dumps(mongo_full, indent=1, default=str), encoding="utf-8")
    (PLANS / f"{case['name']}.postgresql.txt").write_text(
        "\n\n----------\n\n".join(sql_full) + "\n", encoding="utf-8")
    return {"mongodb": mongo_summary, "postgresql": sql_summary}


# --- One case -------------------------------------------------------------------------------------

def measure(case: dict, index: int) -> dict:
    cursors, preparation = prepare_cursors(case) if case.get("after_documents") else ({}, None)

    first, order = {}, SYSTEMS if index % 2 == 0 else SYSTEMS[::-1]
    for system in order:
        first[system] = run(system, case, cursors.get(system))
    if any(first[s]["seconds"] is None for s in SYSTEMS):
        raise SystemExit(f"{case['name']}: timeout in the first run; check correctness with a higher limit")
    if logical(jsonable(first["mongodb"]["response"])) != jsonable(first["postgresql"]["response"]):
        raise SystemExit(f"{case['name']}: MongoDB and SQL results differ; nothing is measured")

    times = {system: [] for system in SYSTEMS}
    timeouts = {system: 0 for system in SYSTEMS}
    for repetition in range(RUNS):
        for system in SYSTEMS if repetition % 2 == 0 else SYSTEMS[::-1]:
            if timeouts[system] >= 3:      # stop a system after three timeouts
                continue
            seconds = run(system, case, cursors.get(system))["seconds"]
            if seconds is None:
                timeouts[system] += 1
            else:
                times[system].append(seconds)

    result = {"name": case["name"], "op": case["op"], "params": case["params"], "covers": case["covers"],
              "results_equal": True, "cursor_preparation": preparation, "systems": {}}
    for system in SYSTEMS:
        result["systems"][system] = {
            "first_run_ms": ms(first[system]["seconds"]),
            "times_ms": [ms(s) for s in times[system]],
            "successful": len(times[system]), "timeouts": timeouts[system],
            "median_ms": ms(statistics.median(times[system])) if times[system] else None,
            "max_ms": ms(max(times[system])) if times[system] else None,
            "commands": len(first[system]["commands"]),
            "response_bytes": size(first[system]["response"]),
        }
    result["plans"] = save_plans(case, cursors)
    return result


# --- Environment and costs ------------------------------------------------------------------------

def shell(command: list[str]) -> str:
    return subprocess.run(command, capture_output=True, text=True).stdout.strip()


def powershell(expression: str) -> str:
    return shell(["powershell", "-NoProfile", "-Command", expression])


def environment() -> dict:
    db = ops.db()
    limits = {}
    for service in ("mongo", "postgres"):
        cpus, memory = shell(["docker", "inspect", "-f", "{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}",
                              f"z3-{service}-1"]).split()
        limits[service] = {"cpus": int(cpus) / 1e9, "memory_gib": int(memory) / 2**30}
    settings = dict(sql_ops.connection().execute(
        "SELECT name, setting || coalesce(unit, '') FROM pg_settings "
        "WHERE name IN ('shared_buffers', 'work_mem', 'random_page_cost', 'effective_cache_size', "
        "'max_parallel_workers_per_gather')").fetchall())
    return {
        "os": platform.platform(),
        "cpu": powershell("(Get-CimInstance Win32_Processor).Name"),
        "cpu_cores_threads": powershell("$p = Get-CimInstance Win32_Processor; \"$($p.NumberOfCores)/$($p.NumberOfLogicalProcessors)\""),
        "ram_gib": round(int(powershell("(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory")) / 2**30, 1),
        "disk": powershell("Get-PhysicalDisk | ForEach-Object { \"$($_.FriendlyName) $($_.MediaType) $($_.BusType)\" }"),
        "docker": shell(["docker", "version", "--format", "{{.Server.Version}}"]),
        "docker_vm": shell(["docker", "info", "--format", "{{.OperatingSystem}}, kernel {{.KernelVersion}}, "
                                                          "{{.NCPU}} CPUs, {{.MemTotal}} bytes"]),
        "container_limits": limits,
        "mongodb": db.command("buildInfo")["version"],
        "mongodb_storage_options": db.client.admin.command("getCmdLineOpts")["parsed"].get("storage", {}),
        "postgresql": sql_ops.connection().execute("SHOW server_version").fetchone()[0],
        "postgresql_settings": settings,
        "python": platform.python_version(),
        "packages": {name: version(name) for name in ("pymongo", "psycopg", "duckdb")},
        "client": "the Python client runs natively on Windows; both databases run in Docker Desktop's Linux VM "
                  "and are reached through 127.0.0.1, the same path for both systems",
    }


def costs() -> dict:
    db = ops.db()
    meta = ops.build()
    collections = {}
    for name in sorted(db.list_collection_names()):
        stats = next(db[name].aggregate([{"$collStats": {"storageStats": {}}}]))["storageStats"]
        collections[name] = {"documents": stats["count"], "data_bytes": stats["size"],
                             "storage_bytes": stats["storageSize"], "index_bytes": stats["totalIndexSize"],
                             "indexes": stats["indexSizes"]}
    # Copies and precomputed data the model adds for reading (BSON bytes).
    copies = next(db.documents.aggregate([{"$group": {
        "_id": None,
        "documents_values": {"$sum": {"$bsonSize": {"values": "$values"}}},
        "documents_events": {"$sum": {"$bsonSize": {"events": "$events"}}},
        "documents_text_preview": {"$sum": {"$bsonSize": {"text": "$text"}}}}}]))
    copies.pop("_id")
    copies["values_collection (V3 summaries)"] = collections["values"]["data_bytes"]
    copies["values.v multikey indexes"] = sum(bytes_ for index, bytes_ in collections["documents"]["indexes"].items()
                                              if index.startswith("values.v"))
    pg = sql_ops.connection()
    # Tables with their TOAST storage (long texts), indexes separately.
    sizes = dict(pg.execute("""
        SELECT n.nspname || CASE WHEN c.relkind = 'i' THEN ' indexes' ELSE ' tables' END,
               sum(CASE WHEN c.relkind = 'i' THEN pg_relation_size(c.oid) ELSE pg_table_size(c.oid) END)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname IN ('z1', 'z1_audit', 'z3_ref') AND c.relkind IN ('r', 'i') GROUP BY 1""").fetchall())
    extra = dict(pg.execute("""SELECT indexrelid::regclass::text, pg_relation_size(indexrelid) FROM pg_index
                               WHERE indexrelid::regclass::text LIKE 'z1.z3_%'""").fetchall())
    return {
        "mongodb_import_s": meta["seconds"], "mongodb_import_total_s": round(sum(meta["seconds"].values()), 1),
        "postgresql_preparation_s": float(pg.execute("SELECT seconds FROM z3_ref.preparation").fetchone()[0]),
        "source_parquet_bytes": sum(f["bytes"] for f in load_manifest()["files"]),
        "mongodb": {"database": {k: v for k, v in db.command("dbStats").items()
                                 if k in ("dataSize", "storageSize", "indexSize", "totalSize")},
                    "collections": collections, "derived_copies_bytes": copies},
        "postgresql": {"database_bytes": pg.execute("SELECT pg_database_size(current_database())").fetchone()[0],
                       "relation_bytes": {k: int(v) for k, v in sizes.items()},
                       "extra_z1_indexes_bytes": extra},
    }


def main() -> None:
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    setup()
    if cases["snapshot"] != ops.snapshot():
        raise SystemExit("tests/cases.json was selected for another snapshot; run python -m z3.check select")
    report = {"snapshot": cases["snapshot"], "runs": RUNS, "timeout_s": TIMEOUT_S,
              "environment": environment(), "costs": costs(), "cases": []}
    for index, case in enumerate(cases["benchmark"]):
        print(f"{case['name']} ...", flush=True)
        result = measure(case, index)
        report["cases"].append(result)
        for system, s in result["systems"].items():
            print(f"  {system:10} first {s['first_run_ms']:>9} ms  median {s['median_ms']:>9} ms  max {s['max_ms']:>9} ms"
                  f"  {s['commands']} commands  {s['response_bytes']:,} B  timeouts {s['timeouts']}", flush=True)
        if result["cursor_preparation"]:
            print(f"  cursor preparation: {result['cursor_preparation']}", flush=True)
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "benchmark.json").write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    print("results/benchmark.json written")


if __name__ == "__main__":
    if sys.argv[1:]:
        raise SystemExit("usage: python -m z3.bench")
    main()
