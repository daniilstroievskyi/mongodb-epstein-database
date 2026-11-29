# DBS2 Z3: MongoDB analytic workspace

MongoDB model, migration and the ten analyst operations (D1–F2) over the pinned
`kabasshouse/epstein-data` snapshot, checked against the PostgreSQL database from Z1.
Documents: the design checkpoint [docs/checkpoint.md](docs/checkpoint.md), the final model
[docs/model.md](docs/model.md), and the final report [docs/report.md](docs/report.md) (changes since the
checkpoint, benchmark, costs, recovery, AI use).

## Environment

| Component | Version |
|---|---|
| MongoDB Community | 8.0.38, image `mongo:8.0.38@sha256:479e85ce…5d01` |
| PostgreSQL (Z1 reference) | 18.3, image `postgres:18.3-bookworm` |
| Python | 3.13.7, Unicode 15.1.0 |
| Packages | `requirements.txt` (pymongo 4.20.2, duckdb 1.5.5, psycopg 3.3.6) |
| Source | `kabasshouse/epstein-data` @ `133ef9f0a539fafc270cde8fa8638dc38d89968d`, 57 shards, 15,725,501 rows |

Both containers are limited to 4 CPUs and 3 GB RAM, so the benchmark compares the same allocation.
The MongoDB WiredTiger cache is 1.5 GB. Ports are bound to `127.0.0.1` only.

## Setup

Requirements:
- Docker with Compose, with at least 6 GB of memory for the two containers.
- Python 3.13.
- About 20 GiB of free disk: Parquet 1.35 GiB, MongoDB 4.7 GiB, and the copy of the Z1 database 13.1 GiB.
- The PostgreSQL volume filled by the Z1 import.

1. **Secrets.** Copy `.env.example` to `.env` and set both passwords (`.env` is not in Git).
   `POSTGRES_PASSWORD` is the password of the existing Z1 database.

2. **Python.**
   ```sh
   py -3.13 -m venv .venv
   .venv/Scripts/python -m pip install -r requirements.txt
   ```
   The commands are for Windows; on Linux or macOS use `python3.13` and `.venv/bin/python`.

3. **Source data.** Downloads only missing files and writes `source-manifest.json`
   (`--verify-only` checks sizes, hashes and row counts offline).
   ```sh
   .venv/Scripts/python -m z3.source
   ```

4. **PostgreSQL reference database.** Z3 uses its own copy of the Z1 database, so Z3 never changes the
   Z1 project. The volume `z1_postgres_data` is the one the Z1 import filled. Copy it once (stop the Z1
   container first; both use port 5432):
   ```sh
   docker volume create z3_postgres_data
   docker run --rm -v z1_postgres_data:/from:ro -v z3_postgres_data:/to postgres:18.3-bookworm \
       sh -c 'cp -a /from/. /to/'
   ```
   The volume is declared `external`, so `docker compose down -v` never deletes it.

5. **Start.**
   ```sh
   docker compose up -d
   docker compose ps          # both services "healthy"
   ```

6. **Build the MongoDB workspace** (about 9 min; drops and rebuilds database `z3`; records snapshot, schema
   version, timings, per-layer row counts and known source issues in `_meta` and `results/build.json`):
   ```sh
   .venv/Scripts/python -m z3.build
   ```

7. **Run an operation** (prints JSON). Parameters are `name=value`; all are optional except the IDs and
   the K1 mode.
   ```sh
   .venv/Scripts/python -m z3.ops D1 dataset=DataSet10 from=2009-01-01 to=2010-01-01
   .venv/Scripts/python -m z3.ops D2 document_id=document:849734
   .venv/Scripts/python -m z3.ops K1 mode=range from=2013-11-06 to=2013-12-07
   ```

   | Op | Parameters |
   |---|---|
   | D1 | `dataset`, `type`, `from` and `to` or `undated_only=true`, `cursor` |
   | D2 | `document_id`, `events_cursor` |
   | D3 | `document_id`, `cursor` |
   | V1 | `document_id`, `type` (person, organization, location, email_address, phone_number), `cursor` |
   | V2 | `value_id`, `dataset`, `from` and `to` or `undated_only=true`, `cursor` |
   | V3 | `value_id` |
   | K1 | `mode` (range, undated or invalid_interval); for range `from` and `to`, at most 31 days; `type`, `cursor` |
   | K2 | `event_id`, `participants_cursor`, `sources_cursor` |
   | F1 | `dataset`, `from` and `to` or `undated_only=true`, `currency`, `category`, `document_id`, `cursor` |
   | F2 | as F1, without `document_id` and `cursor` |
   | TEXT | `document_id`: the full original text, linked from D2 |
   | CALL | `record_id`: control lookup of a communication record by its source ID |

   The period is `[from, to)`. For the next page, pass the page's `next_cursor` back with the same
   filters. D2's `values.next_cursor` continues in V1 as `cursor`.

8. **Correctness checks** (section 7).
   ```sh
   .venv/Scripts/python -m z3.sql_ops prepare   # PostgreSQL helper schema z3_ref, extra indexes, ANALYZE (~1 min)
   .venv/Scripts/python -m z3.check select      # test IDs chosen from the Z1 data -> tests/cases.json (~3 min)
   .venv/Scripts/python -m z3.check sql         # MongoDB vs independent SQL, page by page -> results/sql_check.json
   .venv/Scripts/python -m z3.check refs        # references between collections -> results/reference_check.json
   ```

9. **Tests** (rules, and the synthetic invalid-interval test in a separate database `z3_synthetic`).
   ```sh
   .venv/Scripts/python -m pytest -q tests
   ```

10. **Benchmark** of D2 and V2 (section 8; about 30 min, needs steps 6 and 8 first).
    ```sh
    .venv/Scripts/python -m z3.bench             # -> results/benchmark.json, results/plans/
    ```

## Operation results

- IDs are text with a namespace: `document:1001`, `event:5501`, `value:3f2ac91e07b44d5a19c2`.
  Source IDs are stored as BSON Int64 and never pass through a JavaScript number.
- Ties in a sort order are broken by the logical ID ascending. Within one namespace that is the
  source ID (a 64-bit integer, compared numerically); value IDs are text, compared bytewise.
- List pages have `items`, `has_more` and `next_cursor` (`null` on the last page). A cursor is
  bound to its operation, filters and snapshot and holds the sort key of the last item.
- A missing document, value or event gives `{"status": "not_found"}`; invalid input gives an error.
- **V3 and F2 return all groups at once** (no paging): V3 has at most 413 groups, F2 at most 2,239.
- Days are `YYYY-MM-DD`; amounts are decimal strings with two places, `null` when missing.

## Correctness checks

The expected results come from SQL over Z1's relational tables (`z3/sql_ops.py`), never from
MongoDB. Three Z3 rules cannot be written exactly in SQL (NFKC + casefold, the value-ID hash, the
date parser); `prepare` applies them in Python to the distinct raw values found in Z1 and stores
the results in schema `z3_ref` (`value_ids`, `dates`, `document_types`). It also stores the
metadata of the 11 documents Z1 quarantined for U+0000 in their text, checked against Z1's own
quarantine record. Their texts and 63 chunks are not in Z1, so the D2/D3 test cases avoid them.

Extra indexes on the Z3 copy of the Z1 database: `z1.mentions (raw_document_id)`,
`z1.mentions USING hash (value_raw)`, `z1.event_sources (event_id, source_id)` and `(file_key)`,
`z1.event_participants (event_id, source_id)`, `z1.financial_transactions (file_key)`.
The SQL session uses `work_mem = 64MB` (default 4 MB), so the V2 sort and bitmap stay in memory,
and `random_page_cost = 1.1` for the NVMe SSD (default 4, meant for spinning disks); with the
default the planner reads the whole value-ID table for a document with many values (123 ms instead of 17 ms).

`tests/cases.json` holds 59 cases (IDs, parameters and what each covers): empty results, missing
IDs, input errors, documents without a date, ties on one date with an incomplete last page, the
document with the most values (4,200) and chunks (2,499), the smallest and largest value history
(pages 500–501, after 10,000 documents), D2 → V1 continuation, one-day and multi-day events and
period boundaries, unresolved event sources, zero, negative and missing amounts, and exact
V3/F2 sums. Lists marked `"pages": "all"` are read to the end and also compared with the whole
list from one SQL query, so no item is skipped or repeated. Result: 59/59 cases match.

## Files

| Path | Content |
|---|---|
| `compose.yaml`, `.env.example` | Docker configuration (pinned images, limits, ports) and the template for `.env` |
| `requirements.txt`, `source-manifest.json` | Python packages; the source files with their sizes, SHA-256 hashes and row counts |
| `z3/source.py` | The prescribed input: layers, shards, row counts; download and verification |
| `z3/db.py` | Connections to MongoDB and PostgreSQL from `.env` |
| `z3/rules.py` | Shared rules from section 4: normalization, IDs, dates, money, cursors |
| `z3/build.py` | Import: Parquet → MongoDB collections, validators, indexes, completeness check |
| `z3/ops.py` | The ten operations D1–F2 (and the communication-record lookup) |
| `z3/sql_ops.py` | The same operations in SQL over Z1: the independent reference; helper schema `z3_ref` |
| `z3/check.py` | Test- and benchmark-ID selection, MongoDB vs SQL comparison, reference check |
| `z3/bench.py` | Benchmark of D2 and V2 in both systems, plans, environment and costs |
| `tests/` | Unit tests, synthetic test, `cases.json` (selected test and benchmark IDs) |
| `results/` | `build.json` (layer counts, source issues, sizes), check results, `benchmark.json` (raw times and summaries), `plans/` (all explain outputs) |
| `docs/checkpoint.md` | Design checkpoint, as written before the implementation |
| `docs/model.md` | Final model: collections with sample documents, access paths and indexes, decisions |
| `docs/report.md` | Final report: changes since the checkpoint, benchmark and its interpretation, costs, recovery, AI use |
| `z1_reference/` | Read-only copies of the Z1 date parser and the Z1 relational schema |
| `data/data/` | Parquet source (not in Git) |

## Dates

The Z1 parser accepted only ISO forms. Z3 keeps its results and adds the common source formats,
so that most documents have a usable date (rules at the top of the date section in `z3/rules.py`):

| Status | Documents |
|---|---:|
| usable | 750,520 |
| missing in the source | 637,074 |
| imprecise (year, month or range) | 28,937 |
| unparsable | 7,135 |
| out of window | 1,007 |

Numeric dates are read as US month/day/year: 99.9 % of the 104,162 dates with a weekday prefix
have a matching weekday when read that way, against 7 % when read as day/month/year.
Each date is parsed once in Python; MongoDB and the SQL checks both use that result.
