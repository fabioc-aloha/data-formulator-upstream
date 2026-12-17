# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Deterministic before/after checks for a data transformation.

Pure pandas/numpy: ``compare_frames`` profiles two frames and diffs them
(row counts, column and type changes, nulls introduced, exact duplicate
rows, duplicated join keys, totals reconciliation), and ``format_report``
renders the diff as a compact, stable text report.

This module is deliberately self-contained (pandas, numpy and the standard
library only, no ``data_formulator`` imports): the ``data_verification``
skill's ``verify_transform`` tool inlines this source into the sandbox
script it runs, so the exact code unit-tested here is the code that checks
the agent's tables. Keep it free of ``from __future__`` imports — inlined
mid-script, one would be a syntax error.
"""

import numpy as np
import pandas as pd

# A totals pair reconciles when the sums agree to within this relative
# tolerance (float summation order differs across groupbys; anything
# larger is a real discrepancy, not rounding).
_REL_TOL = 1e-6
# Cap any single list in the rendered report so the report stays a
# one-glance summary even for wide tables.
_MAX_LISTED = 8


def profile_frame(df):
    """Profile one frame: row count, per-column dtype/nulls, duplicate rows."""
    columns = {}
    for name in df.columns:
        series = df[name]
        columns[str(name)] = {
            "dtype": str(series.dtype),
            "nulls": int(series.isna().sum()),
        }
    return {
        "rows": int(len(df)),
        "columns": columns,
        "duplicate_rows": int(df.duplicated().sum()),
    }


def _key_stats(df, keys):
    """Duplication statistics for a join-key column set in one frame."""
    present = [k for k in keys if k in df.columns]
    if len(present) != len(keys) or not keys:
        return None
    key_frame = df[list(keys)]
    duplicated_rows = int(key_frame.duplicated(keep=False).sum())
    if len(key_frame):
        max_multiplicity = int(
            key_frame.groupby(list(keys), dropna=False).size().max()
        )
    else:
        max_multiplicity = 0
    return {
        "rows_in_duplicated_keys": duplicated_rows,
        "distinct_keys": int(len(key_frame.drop_duplicates())),
        "max_multiplicity": max_multiplicity,
    }


def _total_check(before, after, column):
    """Reconcile one numeric column's sum across the two frames."""
    if column not in before.columns:
        return {"status": "not_checked", "reason": "missing from the before table"}
    if column not in after.columns:
        return {"status": "not_checked", "reason": "missing from the after table"}
    if not (
        pd.api.types.is_numeric_dtype(before[column])
        and pd.api.types.is_numeric_dtype(after[column])
    ):
        return {"status": "not_checked", "reason": "not numeric in both tables"}
    sum_before = float(before[column].sum(skipna=True))
    sum_after = float(after[column].sum(skipna=True))
    diff = sum_after - sum_before
    scale = abs(sum_before)
    rel = abs(diff) / scale if scale else (0.0 if diff == 0 else np.inf)
    return {
        "status": "ok",
        "sum_before": sum_before,
        "sum_after": sum_after,
        "diff": diff,
        "rel_diff": float(rel),
        "reconciles": bool(abs(diff) <= _REL_TOL or rel <= _REL_TOL),
    }


def compare_frames(before, after, join_keys=None, total_columns=None):
    """Diff ``after`` against ``before`` and return the report dict.

    ``join_keys``: columns the transformation joined on — duplicated keys
    are reported for both frames so a fan-out (the after frame repeating
    keys the before frame held once) is visible. ``total_columns``:
    numeric columns whose sums must survive the transformation (an
    aggregation that partitions the source, a filter that should not drop
    value); each is reconciled or reported as not checked, with the reason.
    """
    prof_before = profile_frame(before)
    prof_after = profile_frame(after)
    cols_before = prof_before["columns"]
    cols_after = prof_after["columns"]
    shared = sorted(set(cols_before) & set(cols_after))

    nulls_introduced = {}
    for name in shared:
        gained = cols_after[name]["nulls"] - cols_before[name]["nulls"]
        if gained > 0:
            nulls_introduced[name] = gained
    new_column_nulls = {
        name: cols_after[name]["nulls"]
        for name in sorted(set(cols_after) - set(cols_before))
        if cols_after[name]["nulls"] > 0
    }
    dtype_changes = {
        name: (cols_before[name]["dtype"], cols_after[name]["dtype"])
        for name in shared
        if cols_before[name]["dtype"] != cols_after[name]["dtype"]
    }

    report = {
        "rows_before": prof_before["rows"],
        "rows_after": prof_after["rows"],
        "row_delta": prof_after["rows"] - prof_before["rows"],
        "columns_added": sorted(set(cols_after) - set(cols_before)),
        "columns_removed": sorted(set(cols_before) - set(cols_after)),
        "dtype_changes": dtype_changes,
        "nulls_introduced": nulls_introduced,
        "new_column_nulls": new_column_nulls,
        "duplicate_rows_before": prof_before["duplicate_rows"],
        "duplicate_rows_after": prof_after["duplicate_rows"],
        "join_keys": None,
        "totals": {},
    }
    if join_keys:
        stats_before = _key_stats(before, list(join_keys))
        stats_after = _key_stats(after, list(join_keys))
        if stats_before is None or stats_after is None:
            report["join_keys"] = {
                "keys": [str(k) for k in join_keys],
                "status": "not_checked",
                "reason": "a join key is missing from one of the tables",
            }
        else:
            report["join_keys"] = {
                "keys": [str(k) for k in join_keys],
                "status": "ok",
                "before": stats_before,
                "after": stats_after,
                "fanout": bool(
                    stats_after["rows_in_duplicated_keys"]
                    > stats_before["rows_in_duplicated_keys"]
                ),
            }
    for column in total_columns or []:
        report["totals"][str(column)] = _total_check(before, after, column)
    return report


def _listed(names):
    names = list(names)
    if len(names) <= _MAX_LISTED:
        return ", ".join(names) if names else "none"
    return ", ".join(names[:_MAX_LISTED]) + f", +{len(names) - _MAX_LISTED} more"


def _fmt_number(value):
    return f"{value:,.2f}"


def format_report(report, before_name="before", after_name="after"):
    """Render a ``compare_frames`` report as compact, deterministic text."""
    lines = [f"Transform check — {before_name} → {after_name}"]
    lines.append(
        f"rows: {report['rows_before']:,} → {report['rows_after']:,} "
        f"({report['row_delta']:+,})"
    )
    type_changes = report["dtype_changes"]
    type_text = (
        ", ".join(
            f"{name} {old} → {new}"
            for name, (old, new) in sorted(type_changes.items())
        )
        if type_changes
        else "none"
    )
    lines.append(
        f"columns: added [{_listed(report['columns_added'])}]; "
        f"removed [{_listed(report['columns_removed'])}]; "
        f"type changes: {type_text}"
    )
    nulls = report["nulls_introduced"]
    if nulls:
        lines.append(
            "nulls introduced: "
            + ", ".join(
                f"{name} +{count:,}" for name, count in sorted(nulls.items())
            )
        )
    else:
        lines.append("nulls introduced: none in shared columns")
    if report["new_column_nulls"]:
        lines.append(
            "new columns with nulls: "
            + ", ".join(
                f"{name} {count:,}"
                for name, count in sorted(report["new_column_nulls"].items())
            )
        )
    lines.append(
        f"duplicate rows: {report['duplicate_rows_before']:,} → "
        f"{report['duplicate_rows_after']:,}"
    )
    keys = report["join_keys"]
    if keys is not None:
        label = ", ".join(keys["keys"])
        if keys["status"] != "ok":
            lines.append(f"join keys [{label}]: not checked ({keys['reason']})")
        else:
            line = (
                f"join keys [{label}]: rows in duplicated keys "
                f"{keys['before']['rows_in_duplicated_keys']:,} → "
                f"{keys['after']['rows_in_duplicated_keys']:,}; "
                f"max multiplicity {keys['before']['max_multiplicity']} → "
                f"{keys['after']['max_multiplicity']}"
            )
            if keys["fanout"]:
                line += (
                    " — possible fan-out: the after table repeats keys "
                    "the before table held fewer times"
                )
            lines.append(line)
    for column, total in report["totals"].items():
        if total["status"] != "ok":
            lines.append(f"total {column}: not checked ({total['reason']})")
        elif total["reconciles"]:
            lines.append(
                f"total {column}: {_fmt_number(total['sum_before'])} → "
                f"{_fmt_number(total['sum_after'])} — reconciles"
            )
        else:
            lines.append(
                f"total {column}: {_fmt_number(total['sum_before'])} → "
                f"{_fmt_number(total['sum_after'])} "
                f"({total['diff']:+,.2f}) — DOES NOT RECONCILE"
            )
    return "\n".join(lines)
