# Z3 design checkpoint: MongoDB model for the analytic workspace

Source: `kabasshouse/epstein-data` @ `133ef9f0`, 57 shards, 15,725,501 rows (verified by `source-manifest.json`).
MongoDB 8.0.38 in Docker; PostgreSQL 18.3 with the Z1 database as migration source and reference.
Sample documents below are synthetic; names, keys and texts are invented.

## 1. Data facts that drive the model

Measured on the full snapshot, with the Z3 normalization rules (`z3/rules.py`).

| Fact | Value | Consequence |
|---|---|---|
| Documents / with at least one supported value | 1,424,673 / 823,631 | |
| Value-document pairs / distinct values | 4,245,296 / 328,541 | |
| Values per document | median 3, p99 29, max 4,200 (about 290 KiB) | All values of a document fit inside it |
| Documents per value | median 1, p99 108; 35 values with ≥ 10,000; max 311,773 | A value's history cannot be embedded; the reverse direction needs an index |
| Full text, UTF-8 bytes | max 13.3 MB (under 16 MiB); 511 empty | Fits, but must not travel with list reads |
| Chunks per document | max 2,499 (chunks up to 1 MB each) | Chunks cannot be embedded |
| Events: participants / sources per event | max 35 / max 29 | Embeddable |
| Event sources resolved by exact `file_key` | 5,259 of 21,910 | Unresolved sources stay visible with their status |
| Distinct linked events per document | max 352 (374 documents) | Embeddable as short references |
| Transactions resolved by `file_key` / per document | 49,770 of 49,770 / max 254 | |
| Event durations | 65 multi-day events, longest 13 days | Bounds the K1 range scan |
| Mentions whose document ID does not exist | 41 (78 IDs) | Kept outside confirmed links |
| Document dates | 750,520 usable, 637,074 missing, 28,937 imprecise, 7,135 unparsable, 1,007 out of window | |

## 2. Collections and sample documents

IDs: every source object keeps its exact source ID as `_id` (BSON Int64). The collection is the
namespace; operations return logical IDs as text, `"document:1001"`, so a 64-bit ID never passes
through a JavaScript Number. A value ID is `"value:"` + 80 bits of SHA-256 over (type, normalized
text), with deterministic collision suffixes. All dates are parsed once in Python by `z3/rules.py`;
MongoDB stores the result and the SQL checks load the same result.

**`documents`** (1,424,673): the card for D1/V2 and the detail for D2, with all confirmed values embedded.

```js
{ _id: NumberLong(1001),
  file_key: "DS09-000123.pdf", dataset: "DataSet 9",
  type: { raw: "E-mail", norm: "e-mail" },
  date: { raw: "Mon 6/22/2009", status: "usable", precision: "day" },
  day: ISODate("2009-06-22"),                 // usable day, or null (sort and filter key)
  text: { preview: "From: Alice Smith ...",   // first 500 code points, not normalized; null if missing
          more: true },                        // the full text is longer than the preview
  value_count: 42,
  values: [                                    // all confirmed values; sorted by n desc, v asc
    { v: "value:3f2ac91e07b44d5a19c2", t: "person", x: "alice smith", n: 7 },
    { v: "value:0b7d12e55a9f3c8810aa", t: "organization", x: "acme bank", n: 3 } ],
  event_count: 2,
  events: [ { id: NumberLong(5501), headline: "Dinner in Paris" } ],  // distinct, sorted by id
  source: { is_photo: false, ocr_source: null, page_number: 1, ... } } // other source fields as-is
```

**`document_texts`** (1,424,673): `{ _id: NumberLong(1001), text: "<full original text>" }`.

**`chunks`** (2,193,090): `{ _id, doc, index, index_missing, content, char_start, char_end, token_count }`;
missing source values are stored as null.

**`values`** (328,541): one value with its precomputed V3 summary.

```js
{ _id: "value:3f2ac91e07b44d5a19c2", type: "person", text: "alice smith",
  docs: 1250, mentions: 1311,
  by_dataset_year: [                          // dataset asc, year asc, null year last
    { dataset: "DataSet 1", year: 2005, docs: 14 },
    { dataset: "DataSet 1", year: null, docs: 3 } ] }
```

**`mentions`** (10,629,198): every source entity row, for completeness and rebuilds.
`{ _id: NumberLong(77), doc: NumberLong(1001), type: "person", value: "Alice  SMITH", normalized_value: "...", value_id: "value:3f2a...", link: "confirmed" }`.
`link` is `confirmed`, `unsupported_type` (date, reference_number, monetary_amount), `document_not_found`
or `empty_value`. Only confirmed mentions feed `documents.values` and `values`.

**`events`** (3,038): participants and sources embedded, sorted by their source IDs.

```js
{ _id: NumberLong(5501), type: "meeting", headline: "Dinner in Paris", location: "Paris",
  narrative: "...",
  start: { raw: "2008-03-14", status: "usable", day: ISODate("2008-03-14") },
  end:   { raw: null, status: "missing", day: null },
  interval: { status: "valid", start: ISODate("2008-03-14"), end_exclusive: ISODate("2008-03-15") },
  participants: [ { id: NumberLong(8601), name: "Alice Smith", role: "host" } ],
  sources: [ { id: NumberLong(9101), file_key: "DS09-000123.pdf", status: "resolved", doc: NumberLong(1001) },
             { id: NumberLong(9102), file_key: "DS02-777.pdf", status: "unresolved", doc: null } ],
  source: { track: "...", confidence: 0.8, ... } }
```

**`transactions`** (49,770):

```js
{ _id: NumberLong(310), dataset: "DataSet 9",
  date: { raw: "2009-06-22", status: "usable" }, day: ISODate("2009-06-22"), month: "2009-06",
  amount: NumberDecimal("-3824.045"), currency: "USD",   // null amount = missing, never 0
  merchant: "Acme Air", category: "Travel",
  file_key: "DS09-000123.pdf", doc: NumberLong(1001), link: "resolved",
  source: { merchant_raw: "...", card_type: "...", ... } }
```

**Reference layers** in simple form, one MongoDB document per source row with its source ID:
`communication_records` (with parsed `call_date`, document link and status), `persons`, `kg_entities`,
`kg_relationships`, `curated_docs`, `provenance_runs`, `provenance_files`.

**`_meta`**: snapshot (repository, revision, manifest SHA-256), schema version, build status
(`building` / `complete`) and the row count of every layer. Cursors carry the snapshot ID.

## 3. Access paths and indexes

| Op | Commands | Path | Index |
|---|---|---|---|
| D1 | 1 find | `documents` filtered by dataset, `type.norm`, `day` range or `day: null`; sort `day` desc, `_id` asc (null sorts last in descending order); keyset on (`day`, `_id`) | `{day:-1,_id:1}`, `{dataset:1,day:-1,_id:1}`, `{"type.norm":1,day:-1,_id:1}`, `{dataset:1,"type.norm":1,day:-1,_id:1}` |
| D2 | 1 findOne | `documents` by `_id`, projection: card, `date.raw`, `text`, `values` `$slice` 10, `events` `$slice` 20 | `_id` |
| D3 | 1 find | `chunks` by `doc`, sort `index_missing`, `index`, `_id`; keyset | `{doc:1,index_missing:1,index:1,_id:1}` |
| V1 | 1 aggregate | one `documents` by `_id`; `$filter` values by type and after the cursor key (n, v); `$slice` 21 | `_id` |
| V2 | 2 | `values` findOne (header, not_found); `documents` find `{"values.v": id}` + filters, sort `day` desc, `_id` asc, keyset; `$elemMatch` projection gives the value's mention count | `{"values.v":1,day:-1,_id:1}`, `{"values.v":1,dataset:1,day:-1,_id:1}` (multikey) |
| V3 | 1 findOne | `values` by `_id` | `_id` |
| K1 | 1 find | range: `interval.status: "valid"`, `interval.start` in [from − 13 days, to), `interval.end_exclusive > from`, sort start, `_id`; undated / invalid_interval: by status, sort `_id`. The 13-day bound is the longest valid event, stored in `_meta` | `{"interval.status":1,"interval.start":1,_id:1}`, `{"interval.status":1,_id:1}` |
| K2 | 1 aggregate | one `events` by `_id`; participants and sources each `$filter` after their cursor ID, `$slice` 21 | `_id` |
| F1 | 1 find | `transactions` with all filters, sort `day` desc, `_id` asc, keyset | `{doc:1,day:-1,_id:1}`, `{day:-1,_id:1}`, `{dataset:1,day:-1,_id:1}` |
| F2 | 1 aggregate | `$match` F1 filters, `$group` by dataset, `month`, currency, category: count, known and missing amounts, `$sum` of Decimal128 (null when no amount is known) | as F1 |

Each page reads one item more than its limit to set `has_more`. Unique indexes: `documents.file_key`
and every `_id`. Server-side `$jsonSchema` validators enforce types, the date status set, the link
status set and Decimal128-or-null amounts.

## 4. Source of truth and rebuild

The pinned Parquet snapshot is the source of truth, as in Z1. The import reads it in batches
(the same rules as in `z3/rules.py`) and builds the working database from scratch; a repeated run gives
the same result. `_meta.status` is `building` until every collection, index and count check is done.

Derived data in MongoDB, rebuilt by the import: parsed dates and `day`/`month`, text previews,
`documents.values` (from confirmed mentions), `documents.events` (event ID and headline copied from
events resolved by `file_key`), `values` with their V3 summaries, and event intervals.

Correcting the source:
- **Document metadata** (dataset, type or date): rebuild that one `documents` entry; if dataset or
  usable year changed, recompute `by_dataset_year` of its values (at most 4,200). The card is stored
  once, so D1, D2 and V2 see the change together.
- **One transaction amount**: rebuild that one `transactions` entry. F2 is computed at read time, so
  nothing else changes.

## 5. Model decisions

**1. A document's values are embedded in the document; the reverse direction uses a multikey index.**
- *Alternative A:* a `value_docs` collection with one entry per value-document pair (4.25 million)
  carrying a copy of the document card (extended reference).
- *Alternative B:* group `mentions` at read time.
- *Choice:* embedding. D2 and V1 read one document; V2 walks the index `{"values.v", day, _id}`
  and reads cards from the same `documents` collection that D1 and D2 use, so the metadata exists once.
- *Cost:* the largest document carries 4,200 values (290 KiB); V2 fetches whole documents (cards plus
  value arrays) for its 20 items; the multikey index has 4.25 million keys. Alternative A would make V2
  read narrow entries, but every document correction would then touch up to 4,200 copies.

**2. Full text is stored apart from the card, with a 500-code-point preview in the card.**
- *Alternative:* keep the text in `documents`. The largest text (13.3 MB) would still fit.
- *Choice:* separate. Otherwise every D1, D2 and V2 read would pull whole texts into the cache.
- *Cost:* a second collection, a preview copy, and a second command to read the full text.

**3. The V3 summary is precomputed per value (computed pattern); V2 and F2 are not.**
- *Alternative:* compute V3 at read time by grouping the value's documents by dataset and year.
- *Choice:* precompute. For the largest value that grouping would read 311,773 documents on every call.
- *Cost:* build time, and the summaries of affected values must be recomputed after a document correction.
- V2 needs only one page, which the index gives directly. F2 groups at most 49,770 transactions and
  is 2 % of calls, so a stored summary would only add work to every amount correction.

**4. Event participants and sources are embedded in the event; documents keep short event references.**
- *Alternative:* separate collections, or `$lookup` from documents to event sources at read time.
- *Choice:* embed. Both lists are small (≤ 35 and ≤ 29), so K2 is one read. A document stores the
  event ID and headline of its resolved events (≤ 352), so D2 needs no join.
- *Cost:* a corrected event headline must also be updated in the documents that reference the event.

**5. Chunks and transactions are separate collections that refer to the document.**
- Up to 2,499 chunks of up to 1 MB each could exceed 16 MiB if embedded. F1 and F2 work across all
  documents, so embedding transactions in documents would make the global list and the summary harder.

## 6. Trade-offs between operations

- **D2, V1 and V2: value preview and reverse direction.** Embedding makes D2 and V1 one read each and
  avoids copies. The price is paid by V2, which reads larger documents than a narrow value-document
  collection would.
- **V2 and V3: a small page against an exact summary.** V2 uses a keyset over an index, so page
  10,000 costs the same as page 1. V3 is stored, which moves its cost from reading to building and to
  source corrections.
- **D1, D2 and V2: the same metadata.** One stored card serves all three, so a correction is one
  write. The cost is four D1 indexes and two V2 indexes on the same collection.

## 7. Benchmark plan

D2 and V2, which read value-document links in opposite directions, possibly with F2. Cases: a document
with typical and with the most values; a typical value, the largest value (311,773 documents) and a
page after 10,000 documents. Hypothesis: MongoDB answers D2 with one read, where SQL joins documents and
mentions and groups them, so D2 should be faster in MongoDB. V2 should be close, because both systems
walk an index on (value, date, document); MongoDB fetches larger documents, while SQL joins to the card.
