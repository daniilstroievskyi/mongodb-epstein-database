# Z1 reference copy (read-only)

Two files copied unchanged from the finished Z1 project (commit `54f9fb6`). Z3 does not modify them.

| File | Why Z3 needs it |
|---|---|
| `scripts/z1_transform.py` | The Z1 date parser. `tests/test_rules.py` loads it to show that every date form Z1 accepted keeps its meaning in the Z3 parser. |
| `sql/schema.sql` | The Z1 relational schema (`z1.*`) that the SQL checks and the benchmark query. |
