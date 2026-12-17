---
name: data_verification
description: Verify a data transformation with deterministic checks (row counts, duplicates, nulls, totals) and report only what was actually checked.
when_to_use: >-
  After deriving, cleaning, joining, aggregating or filtering a table the user
  will rely on; when a result's size or values look surprising; or when the user
  asks whether a transformation is correct.
always_on: false
tools:
  - verify_transform
actions: []
---

# Data verification

A transformation is not done when the code runs; it is done when cheap
deterministic checks confirm the result is the one intended. The checks are
arithmetic, not judgment: row counts, duplicates, nulls, totals. Run them in
the same flow as the work — they add seconds, not turns.

## Two ways to check

**In the same Python call (preferred).** When `execute_python_script` or a
`visualize` transform builds a result from a frame you still hold, append the
quick-check block below to that same script, passing the input frame, the
result frame, the join keys and any total columns. It prints the report into
the same output you already read — no extra call.

```python
def quick_check(before, after, join_keys=None, total_columns=None):
    lines = [f"rows: {len(before):,} -> {len(after):,} ({len(after) - len(before):+,})"]
    shared = [c for c in before.columns if c in after.columns]
    gained = {c: int(after[c].isna().sum() - before[c].isna().sum()) for c in shared}
    gained = {c: n for c, n in gained.items() if n > 0}
    lines.append("nulls introduced: " + (", ".join(f"{c} +{n:,}" for c, n in sorted(gained.items())) or "none"))
    lines.append(f"duplicate rows: {int(before.duplicated().sum()):,} -> {int(after.duplicated().sum()):,}")
    for keys in ([list(join_keys)] if join_keys else []):
        b = int(before.duplicated(subset=keys, keep=False).sum())
        a = int(after.duplicated(subset=keys, keep=False).sum())
        lines.append(f"join keys {keys}: rows in duplicated keys {b:,} -> {a:,}" + (" — possible fan-out" if a > b else ""))
    for c in (total_columns or []):
        sb, sa = float(before[c].sum()), float(after[c].sum())
        ok = abs(sa - sb) <= 1e-6 * max(1.0, abs(sb))
        lines.append(f"total {c}: {sb:,.2f} -> {sa:,.2f} " + ("(reconciles)" if ok else "(DOES NOT RECONCILE)"))
    print("\n".join(lines))
```

**After the fact.** When the input and the result already exist as session
tables, call `verify_transform(before_table, after_table, join_keys,
total_columns)`. It runs the full check set (also column and type changes)
in the sandbox and returns the same kind of report.

## Reading the report

- **Rows.** A filter explains a drop, a join explains growth up to the
  match rate. Growth you cannot explain is the finding.
- **Join keys / fan-out.** If the after table repeats keys the before table
  held once, the other side of the join had duplicates and every measure
  downstream is inflated. Fix the join (deduplicate the other side, or
  aggregate first) — do not present the result as correct.
- **Nulls introduced.** A join or lookup that adds nulls means unmatched
  keys; a cast that adds nulls means values that did not parse. Name the
  count, not just the column.
- **Totals.** A sum that should survive an aggregation or filter but does
  not reconcile means rows were dropped, duplicated, or revalued. Find out
  which before answering from the table.
- A check that comes back **not checked** (missing or non-numeric column)
  was not verified — say so; do not round it up to "verified".

## Reporting and honesty

- Quote only numbers a check actually printed. Never invent a column,
  value, unit, or total, and never infer a full-population figure from a
  preview sample.
- In your reply, one line carries the outcome: what was checked and the
  headline numbers, e.g. "Verified: 1,000 → 998 rows after the join on
  `customer_id` (no fan-out); `amount` totals reconcile; the join added
  nulls to `region` for 12 unmatched rows."
- If a check fails, say so plainly and fix the transformation or disclose
  the discrepancy — never bury a failed check under a confident summary.
- If the checks could not run (table not materialized, code error), say
  the result is **not verified**. Claiming verification that did not happen
  is worse than skipping it.

## Worked example

Joining `orders` (1,000 rows) to `customers` on `customer_id`, where
`customers` lists two head-office rows for one account:

```
rows: 1,000 -> 1,012 (+12)
join keys ['customer_id']: rows in duplicated keys 0 -> 24 — possible fan-out
total amount: 152,340.50 -> 154,102.00 (DOES NOT RECONCILE)
```

The join multiplied 12 orders and inflated the total. The right move is to
deduplicate `customers` (or aggregate it to one row per `customer_id`),
re-run, and only then answer — reporting "1,000 → 1,000 rows; totals
reconcile" once the re-check passes.
