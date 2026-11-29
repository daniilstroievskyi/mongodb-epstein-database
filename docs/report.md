# Z3 final report: MongoDB analytic workspace

The design checkpoint is [checkpoint.md](checkpoint.md), the final model is [model.md](model.md), and
setup and reruns are in the [README](../README.md).
Raw measurements are in [results/benchmark.json](../results/benchmark.json) and all plans in
[results/plans/](../results/plans/). Sample data in the documentation is synthetic.

## 1. Environment

| Item | Value |
|---|---|
| Snapshot ID / schema version | `133ef9f0a539-310e8fc9e7ae-z3-model-1` (source revision, manifest SHA-256, schema) / `z3-model-1` |
| Source | `kabasshouse/epstein-data` @ `133ef9f0a539fafc270cde8fa8638dc38d89968d`, 57 shards, 15,725,501 rows, 1.35 GiB |
| MongoDB / PostgreSQL | 8.0.38 (`mongo:8.0.38@sha256:479e85ce…5d01`, WiredTiger cache 1.5 GB) / 18.3 with the Z1 database |
| Client | Python 3.13.7 (Unicode 15.1.0), pymongo 4.20.2, psycopg 3.3.6, duckdb 1.5.5 |
| Hardware, OS | Intel i7-14650HX (16 cores, 24 threads), 15.8 GiB RAM, 1 TB NVMe SSD, Windows 11 (10.0.26200) |
| Docker | Docker Desktop 29.8.2 (WSL2 VM); each database limited to 4 CPUs and 3 GB RAM |

Both databases run in Docker's Linux VM, and the native Windows client reaches them through `127.0.0.1`.
Each command pays the same small port-forwarding cost in both systems; no native run was made.
PostgreSQL keeps `shared_buffers` at 160 MB. The SQL session sets `work_mem = 64MB`, so the V2 sort stays
in memory, and `random_page_cost = 1.1` for the SSD; with the default of 4, D2 on the large document
took 123 ms instead of 17 ms.

## 2. Changes since the checkpoint

The final model ([model.md](model.md)) is the checkpoint's, with these changes:

- **D2 is one `aggregate` instead of `findOne`.** `$filter` after the events cursor and `$slice` 21 page
  the event list in the same command.
- **Sizes were measured in BSON bytes.** The largest document is 393,438 bytes; the checkpoint estimated
  290 KiB. An embedded value takes about 93 bytes, so a document would reach 16 MiB only at about
  180,000 values, 43 times the largest count today. The largest full text, stored on its own, is
  13,315,799 bytes, under the 16 MiB limit.
- **`_meta` also records** the step times (§8), known source issues (§7) and the largest document sizes
  (§4). The build writes the record to [results/build.json](../results/build.json).

**A deviation from §4, already in the checkpoint: Z1's date parser is extended.**
- §4 asks for Z1's deterministic parsing, but Z1's parser accepts only ISO forms such as `2005-07-04`.
  Most source dates look like `Mon 6/22/2009` or `July 4, 2005`, so with it only 20,136 of 1,424,673
  documents would have a usable date.
- Z3 keeps every Z1 result (checked by `tests/test_rules.py`) and adds the common forms: US
  month/day/year, `July 4, 2005`, and a weekday name, which must match the date. A missing day is
  never guessed. 750,520 documents now have a usable date.
- The rules are in `z3/rules.py` and in the README. Each date is parsed once in Python, and MongoDB and
  SQL both use that result.

**Correctness:** 15 reference checks find no problem, MongoDB and independent SQL over Z1 agree on all 59
cases page by page (`results/sql_check.json`), and 46 tests pass.

**Completeness and known source problems** (`results/build.json`). All 14 layers arrived in full: every
source row is one MongoDB document, or, for `event_participants` and `event_sources`, one entry embedded
in `events`. Every transaction and communication record resolves to a document. Known problems are
stored as they are, with a status:

| Problem | Rows | How it is stored |
|---|---:|---|
| Mention of another type (reference number, date, monetary amount) | 6,352,964 | `mentions`, `link: unsupported_type`; not a value |
| Mention whose document does not exist | 41 | `mentions`, `link: document_not_found`; not a value |
| Event source whose `file_key` matches no document | 16,651 of 21,910 | `events.sources`, `status: unresolved`, `doc: null` |
| Document date not usable | 674,153 | raw text and status (637,074 missing, 28,937 imprecise, 7,135 unparsable, 1,007 out of window); `day: null` |
| Event without a usable start | 26 | `interval.status: undated` |
| Transaction without a usable date / amount | 269 / 551 | `day: null` / `amount: null`, never 0 |
| Communication record without a usable call date | 8 | raw text and status (6 missing, 2 unparsable) |
| Text containing U+0000 | 11 documents, 15 chunks | stored unchanged. Z1 quarantined 74 rows: these 11 documents and 63 chunks (the 15 plus all chunks of the 11 documents). |

## 3. Benchmark: D2 and V2

**Hypothesis, from the checkpoint before measuring.**
- **D2** (document → its values) should be faster in MongoDB: one read instead of joining and grouping mentions.
- **V2** (value → its documents) should be close, because "both systems walk an index on (value, date, document)".

**The V2 half was wrong.** In Z1 the value is in `mentions` and the date is in `documents`, and an index
cannot span two tables.

**Cases.** `python -m z3.check select` chose them from the data before measuring and saved them in
`tests/cases.json`.

| Case | Selected |
|---|---|
| D2 common | `document:427`, 3 values: the median |
| D2 large | `document:1433609`, 4,200 values: the most |
| V2 common | `value:6103d9a615f1336019c6`, 1,344 documents. Half of all document–value links belong to values with at most this many documents, so this is the median history of a value opened from a document. |
| V2 large | `value:84cd9bce3597432d0c15`, 311,773 documents: the most frequent value |
| V2 deep | the same value, the page after 10,000 documents |

**Method** (`python -m z3.bench`, [z3/bench.py](../z3/bench.py)), after `ANALYZE`:
- One first run per system, recorded separately and not called cold, because the cache is not
  controlled. Both responses must be identical before anything is measured.
- Ten runs per system, one request at a time, alternating which system goes first. Each is timed in the
  client from the parameters to the complete response, with a 30 s timeout in both (none occurred).
- Outside the timing: commands, response bytes and the plans of one more run. The deep cursor is
  prepared by following 500 pages in each system, timed separately; both mark the same boundary,
  (2018-10-09, 768341).

**Results** (client time in ms):

| Case | MongoDB median / max / first | PostgreSQL median / max / first | Commands M / P | Response bytes M / P |
|---|---|---|---|---|
| D2 common | **0.94** / 1.25 / 1.73 | **2.64** / 4.47 / 12.61 | 1 / 3 | 693 / 693 |
| D2 large | **1.50** / 1.86 / 4.89 | **15.0** / 17.35 / 159.81 | 1 / 3 | 2,162 / 1,980 |
| V2 common | **2.31** / 2.95 / 3.77 | **13.7** / 15.3 / 62.26 | 2 / 2 | 4,206 / 3,933 |
| V2 large | **2.72** / 4.18 / 5.37 | **1,800** / 2,296 / 5,917 | 2 / 2 | 4,148 / 3,875 |
| V2 deep | **2.76** / 12.69 / 5.23 | **1,795** / 1,814 / 1,820 | 2 / 2 | 3,913 / 3,640 |

Preparing the deep cursor (500 pages) took 1.3 s in MongoDB and 905 s in PostgreSQL. The responses are
logically identical. MongoDB's are larger only because its cursor is a base64 token, while SQL returns the plain sort key.

### Queries side by side

**D2: document detail** (`document:1433609`)

<table><tr><th>MongoDB: 1 command</th><th>PostgreSQL: 3 statements</th></tr><tr><td valign="top"><pre>
db.documents.aggregate([
  { $match: { _id: NumberLong(1433609) } },
  { $project: {
      file_key: 1, dataset: 1, type: 1,
      "date.status": 1, "date.raw": 1, day: 1,
      text: 1, value_count: 1,
      values: { $slice: ["$values", 10] },
      events: { $slice: [
        { $filter: { input: "$events",
            cond: { $gt: ["$$this.id", AFTER] } } },
        21 ] } } }
])
// first events page: cond is { $literal: true }
</pre></td><td valign="top"><pre>
SELECT d.id, d.file_key, d.dataset, d.type_raw,
       d.type_norm, d.day, d.date_status, d.date_raw,
       left(d.full_text, 500) AS preview,
       coalesce(length(d.full_text) &gt; 500, false) AS more
FROM z3_ref.documents d WHERE d.id = 1433609;

SELECT value_id, type, text, n, count(*) OVER () AS total
FROM z3_ref.document_values WHERE doc = 1433609
ORDER BY n DESC, value_id COLLATE "C" LIMIT 10;

SELECT DISTINCT s.event_id AS id, e.headline
FROM z1.event_sources s
JOIN z1.events e ON e.source_id = s.event_id
WHERE s.file_key = %(file_key)s AND s.event_id &gt; %(after)s
ORDER BY s.event_id LIMIT 21;

-- view z3_ref.document_values
SELECT m.raw_document_id AS doc, v.value_id, v.type,
       v.text, count(*) AS n
FROM z1.mentions m
JOIN z3_ref.value_ids v ON v.entity_type = m.entity_type
                       AND v.value_raw = m.value_raw
WHERE EXISTS (SELECT 1 FROM z3_ref.documents d
              WHERE d.id = m.raw_document_id)
GROUP BY m.raw_document_id, v.value_id, v.type, v.text
</pre></td></tr></table>

**V2: documents with a value** (the deep page; page 1 has no keyset condition)

<table><tr><th>MongoDB: 2 commands</th><th>PostgreSQL: 2 statements</th></tr><tr><td valign="top"><pre>
db.values.findOne(
  { _id: "value:84cd9bce3597432d0c15" },
  { type: 1, text: 1 })

db.documents.find(
  { "values.v": "value:84cd9bce3597432d0c15",
    $or: [ { day: { $lt: ISODate("2018-10-09") } },
           { day: ISODate("2018-10-09"),
             _id: { $gt: NumberLong(768341) } },
           { day: null } ] },
  { file_key: 1, dataset: 1, type: 1,
    "date.status": 1, day: 1,
    values: { $elemMatch:
      { v: "value:84cd9bce3597432d0c15" } } })
  .sort({ day: -1, _id: 1 }).limit(21)
</pre></td><td valign="top"><pre>
SELECT v.type, v.text FROM z3_ref.value_ids v
WHERE v.value_id = 'value:84cd9bce3597432d0c15'
  AND EXISTS (
    SELECT 1 FROM z1.mentions m
    WHERE m.entity_type = v.entity_type
      AND m.value_raw = v.value_raw
      AND EXISTS (SELECT 1 FROM z3_ref.documents d
                  WHERE d.id = m.raw_document_id))
LIMIT 1;

SELECT d.id, d.file_key, d.dataset, d.type_raw,
       d.type_norm, d.day, d.date_status, v.n
FROM z3_ref.document_values v
JOIN z3_ref.documents d ON d.id = v.doc
WHERE v.value_id = 'value:84cd9bce3597432d0c15'
  AND (d.day &lt; '2018-10-09'
       OR (d.day = '2018-10-09' AND d.id &gt; 768341)
       OR d.day IS NULL)
ORDER BY d.day DESC NULLS LAST, d.id LIMIT 21;
</pre></td></tr></table>

`z3_ref.documents` is a view over Z1's documents. It adds the 11 documents Z1 quarantined, and the
normalized type and parsed date from helper tables, which §8 allows (see the README).

### Plans

The two systems report different metrics: MongoDB counts keys and documents examined, PostgreSQL rows
per plan node and 8 KiB buffers. The times from `EXPLAIN ANALYZE` include its own overhead.

| Case | MongoDB | PostgreSQL |
|---|---|---|
| D2 common | `IDHACK`: 1 key, 1 document | Index lookups only. The values statement turns 4 mentions into 3 values. All 3 statements together take 0.14 ms on the server. |
| D2 large | `IDHACK`: 1 key, 1 document. `$slice` cuts the 4,200 values to 10 on the server. | Values statement: 4,352 mentions read by index, 4,352 lookups in `value_ids`, a sort and `GroupAggregate` into 4,200 values, a window count, and a top-10 sort. 8,857 buffers, 14.6 ms. |
| V2 common | `values` by `_id`, then `documents` through `IXSCAN values.v_1_day_-1__id_1` and `FETCH`: 21 keys, 21 documents | 1,344 mentions through the hash index → `GroupAggregate` → 1,344 document lookups → hash joins to dates and types → top-N sort → 21 rows. 13,132 buffers, 14.7 ms. |
| V2 large | The same plan: 21 keys, 21 documents, 1 ms | 314,168 mentions → a 36 MB sort → 311,773 groups → 311,773 document lookups → top-N sort → 21 rows. 2,611,242 buffer hits and 352,091 reads, 2,064 ms. |
| V2 deep | `SORT_MERGE` of the keyset's three branches: 23 keys, 22 documents, 2 ms | As V2 large. The keyset condition removes rows only after the join. 2,017 ms. |

### Answers to the §8 questions

**1. Which system expresses the operation more simply?**
- **D2: MongoDB.** One `aggregate` returns the card, preview, top values and first events page. SQL needs
  3 statements, because one would multiply the rows of three lists, and its values statement alone needs
  a join, `GROUP BY`, `EXISTS` and a window count. MongoDB's simplicity was paid for at import.
- **V2: about equal.** Both use 2 commands with the same keyset condition. The SQL is more declarative
  (join, `GROUP BY`, `NULLS LAST`); MongoDB needs no `$lookup`, only an `$elemMatch` projection for the
  mention count.

**2. Which is easier to change?**
- **D2, adding each preview value's document count: easier in MongoDB.** The count is stored in
  `values.docs`, so it is one more command, `values.find({_id: {$in: [10 IDs]}})`. SQL must group every
  mention of those values, about 314,000 rows for a frequent value.
- **V2, adding a document-type filter: easier in SQL.** It is one more `AND d.type_norm = …`, with the same
  plan and cost. In MongoDB it is one more condition too, but the index has no type, so for a rare type it
  may fetch up to 311,773 documents unless a new multikey index `{values.v, type.norm, day, _id}` (about
  90 MiB) is added.

**3. Which is faster, and what explains the difference?** MongoDB, in all five cases.
- **D2 common: 0.94 vs 2.64 ms.** The difference is small but stable: the runs do not overlap. SQL
  spends only 0.14 ms on the server, so the gap is three round trips and three plannings instead of one.
- **D2 large: 1.5 vs 15 ms.** SQL groups 4,352 mentions on every call. MongoDB reads values that were
  grouped at import.
- **V2: 2.3 vs 13.7 ms (common), 2.7 vs 1,800 ms (large), 2.8 vs 1,795 ms (deep).** MongoDB reads 21 keys
  and 21 documents whatever the history length or page depth. SQL must group and join the whole history
  before it can sort, so its cost grows with the history and the deep page costs as much as the first.
- **Unstable runs:** one MongoDB deep-page run took 12.7 ms (the other nine at most 3.8 ms), and the first
  SQL run of V2 large (5.9 s) was three times the median, probably because its pages were not yet cached.

**4. What do the language, indexes, embedding, duplication and precomputation contribute?**
- **Language:** little. Both systems use 1–3 short statements; the data layout makes the difference.
- **Embedding:** decisive for D2. The values and the event links are inside the document.
- **Index:** decisive for V2. It depends on embedding: because the value and the date are in one
  document, a multikey index can return the page already in the answer's order.
- **Duplication:** each value's type and text in every document containing it (part of the 374 MiB of
  embedded values), event headlines (25 MiB) and text previews (625 MiB).
- **Precomputation:** each document's mention counts and their order. Value IDs and parsed dates are
  precomputed in both systems, so they do not explain the difference.
- **Moved from reading to the build:** normalizing 4.28 million mentions, grouping them into 4.25 million
  pairs, sorting each document's values, resolving event links and building the multikey index: 215 + 28
  + 25 s of the 530 s import. SQL repeats the grouping on every read.

**5. Recommendation: the MongoDB model.**
- **Calls:** D1, D2 and V2 make up 70 % of calls. Each costs 1–3 ms whatever the size of the document
  or the history. On Z1, V2 costs 1.8 s per page for frequent values.
- **Costs:** about 1.1 GiB of copies plus 184 MiB of indexes, a 9-minute rebuild, and more expensive
  metadata corrections (section 5).
- **PostgreSQL:** to match V2 it would need a materialized (value, day, document) table, which is the
  optional variant in §8. It was not built.

**Scenario: F2 rises to 25 % of calls and D2 falls to 7 %.** I would change only F2.
- **D2 falling changes nothing.** The embedded values still serve V1 and the V2 index.
- **F2 groups the transactions on every call.** An informal check outside the benchmark (7 runs, results
  equal to SQL) took 68 ms unfiltered, 83 ms for one dataset and 10 ms for one year: 25–70 times slower
  than D2 or V2. At 25 % of calls, F2 is no longer a rarely used summary.
- **Change:** store one summary per (dataset, month, currency, category), at most 2,239 documents plus
  the undated group, and read it for whole-month periods. A period that starts or ends mid-month
  computes only those edge months from `transactions`.
- **Price:** an amount correction must also recompute its summary group from the transactions. Adding
  the difference with `$inc` would be wrong, because repeating the repair would add it twice.

## 4. Model costs

Measured separately from the read times.

| Cost | Value |
|---|---|
| MongoDB import | **529.7 s**: 215 s value IDs, pairs and event links; 61 s documents and texts; 28 s embedding values; 14 s V3 summaries; 68 s mentions; 52 s chunks; 19 s events, transactions and reference layers; 25 s indexes; 48 s checks |
| PostgreSQL helper preparation | **28.3 s** for the `z3_ref` tables, extra indexes and `ANALYZE` (the Z1 import itself is not counted) |
| MongoDB size | 11.22 GiB uncompressed. On disk: 4.14 GiB data + 0.60 GiB indexes = **4.74 GiB** |
| Copies for reading (uncompressed) | text previews 625 MiB, embedded values 374 MiB, event links 25 MiB, `values` with V3 summaries 74 MiB |
| Indexes for reading | V2 multikey indexes **184 MiB**, four D1 indexes 83 MiB |
| PostgreSQL size | **13.11 GiB** in total: z1 tables 8.28 GiB, z1 indexes 2.76 GiB (of which the extra Z3 indexes are 490 MiB), z1_audit 1.97 GiB, z3_ref 73 MiB |

The two disk totals are not directly comparable. WiredTiger compresses every block, PostgreSQL
compresses only long values, and Z1 also keeps its audit tables.

## 5. Recovery after a source correction

**Source of truth.** The pinned Parquet snapshot; Z1 was imported from the same files. A correction
arrives as a new revision or as a corrected shard.

**Procedure** (the batch rebuild that §9 allows):
1. Set the new revision in `z3/source.py` and run `python -m z3.source`. It downloads the changed files
   and writes a new manifest.
2. Run `python -m z3.build` (about 9 minutes). It drops `z3` and rebuilds every collection, embedded
   list, summary and index. While `_meta.status` is `building` the operations refuse to answer, the new
   snapshot ID invalidates every old cursor, and a repeated run gives the same database.
3. Verify with `_meta.counts` and `python -m z3.check refs`. Once Z1 has been reimported from the same
   snapshot, run `python -m z3.sql_ops prepare`, `check select` and `check sql`.

The table shows what each correction changes, which is also what a targeted repair would have to update.

| | Document metadata (dataset, type or date) | Amount of one transaction |
|---|---|---|
| **Source of truth** | one row of the `documents` layer | `amount` in one `financial_transactions` row. The double is converted with `Decimal(repr(float))` to Decimal128, the same value as SQL's `amount_raw::numeric`. |
| **Copies** | The card in `documents`. It is stored once, so D1, D2 and V2 change together. | `amount` in one `transactions` document. Transactions are not embedded anywhere. |
| **Index entries** | The entries of the indexes that contain the changed field. A date change touches all 4 D1 indexes and, in both V2 multikey indexes, one entry per value of the document (median 3, up to 4,200). A dataset change touches 2 D1 indexes and one V2 index; a type change touches 2 D1 indexes. | none: no index contains `amount` |
| **Summaries** | `values.by_dataset_year` of each of the document's values (up to 4,200), recomputed from that value's documents. Only needed if the dataset or the usable year changes. | None stored. F2 groups on every call, so its sum changes by exactly the difference and the count stays the same. A change between a missing and a known amount also changes the known/missing counts. |
| **Also** | If the `file_key` itself is corrected, the links that match on it: `transactions`, `events.sources`, `documents.events`, `communication_records`, and the unique index. | A targeted repair is one `$set`, which is safe to repeat. |
| **Z1** | one row, nothing else stored | one row |

The optional practical test from §9 was not done.

## 6. Record of AI use

**Tool:** Claude Code (Claude Opus 5.5) in VS Code, used throughout the assignment.

**Division of work.** I directed the work and reviewed each part before moving on. I set the scope:
only what the assignment requires, with simple, readable code in few files. I also made the key
decisions: to compare tied IDs numerically, to parse each date once in Python instead of keeping a
second parser in SQL, and to leave my Z1 project untouched. The PostgreSQL reference is my own database
from Z1. I inspected the built database in MongoDB Compass, went through the model, the code and the
results until I understood each part, and had the report checked against the assignment and
shortened. Claude read the assignment, profiled the data, helped propose the model, wrote the code,
checks, tests and benchmark, and drafted the documents.

**How its work was verified:**
- **Results:** independent SQL over Z1, which uses no MongoDB code, agrees on all 59 cases page by page
  and on the full lists. Completeness counts and 15 reference checks pass.
- **Tests:** 46 pass, including the date rules against Z1's parser and a synthetic invalid-interval test.
- **Choices checked on the full data before adoption:** US month/day/year (99.9 % of 104,162 dates with
  a weekday name match it, against 7 % for day/month/year), amounts (0 differences from
  `amount_raw::numeric`), value IDs (0 collisions) and document sizes (measured in BSON bytes).
- **Benchmark:** every claim was checked in the plans, which exposed two AI mistakes: a first SQL header
  query that grouped 314,000 mentions (rewritten with `EXISTS`) and the wrong V2 hypothesis. The
  PostgreSQL settings were adopted only after measurement. `explain` showed that the MongoDB plan for
  the keyset's `day: null` branch is cheap even for a value whose documents all have dates (41 keys, 15 ms).
