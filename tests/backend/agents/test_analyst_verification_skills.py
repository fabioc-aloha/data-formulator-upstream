from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path

import pandas as pd
import pytest

from data_formulator.analyst.skills import build_registry
from data_formulator.analyst.skills.base import SkillContext
from data_formulator.analyst.skills.data_verification import checks
from data_formulator.analyst.skills.data_verification.skill import get_skill


pytestmark = [pytest.mark.backend]


# ---------------------------------------------------------------------------
# Registry: both skills are discovered with the right surfaces.
# ---------------------------------------------------------------------------


def test_registry_discovers_both_skills() -> None:
    registry = build_registry()

    verification = registry.metas["data_verification"]
    assert verification.tool_names == ("verify_transform",)
    assert verification.action_names == ()
    assert registry.get_skill("data_verification") is not None
    assert {
        spec["function"]["name"] for spec in registry.tools_for(["data_verification"])
    } == {"verify_transform"}

    craft = registry.metas["chart_craft"]
    assert craft.tool_names == ()
    assert craft.action_names == ()
    # Guidance-only: discoverable and loadable, but no code module.
    assert registry.get_skill("chart_craft") is None
    assert registry.tools_for(["chart_craft"]) == []

    assert "verify_transform" in registry.load_body("data_verification")
    assert "One sentence first" in registry.load_body("chart_craft")


# ---------------------------------------------------------------------------
# checks.py: the deterministic profiling helper.
# ---------------------------------------------------------------------------


def _orders() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "order_id": [1, 2, 3, 4],
            "customer_id": [10, 11, 12, 13],
            "amount": [100.0, 200.0, 300.0, 400.0],
            "region": ["N", "S", "N", "W"],
        }
    )


def test_compare_detects_join_fanout() -> None:
    before = _orders()
    # The customers side carried customer 11 twice, so its order fans out.
    after = pd.DataFrame(
        {
            "order_id": [1, 2, 2, 3, 4],
            "customer_id": [10, 11, 11, 12, 13],
            "amount": [100.0, 200.0, 200.0, 300.0, 400.0],
            "region": ["N", "S", "S", "N", "W"],
            "segment": ["a", "b", "b", "a", "c"],
        }
    )
    report = checks.compare_frames(
        before, after, join_keys=["customer_id"], total_columns=["amount"]
    )
    assert report["row_delta"] == 1
    assert report["columns_added"] == ["segment"]
    keys = report["join_keys"]
    assert keys is not None and keys["status"] == "ok"
    assert keys["before"]["rows_in_duplicated_keys"] == 0
    assert keys["after"]["rows_in_duplicated_keys"] == 2
    assert keys["fanout"] is True
    assert report["totals"]["amount"]["reconciles"] is False
    text = checks.format_report(report, "orders", "orders_joined")
    assert "possible fan-out" in text
    assert "DOES NOT RECONCILE" in text


def test_compare_clean_aggregation_reconciles() -> None:
    before = _orders()
    after = before.groupby("region", as_index=False)["amount"].sum()
    report = checks.compare_frames(before, after, total_columns=["amount"])
    assert report["rows_before"] == 4
    assert report["rows_after"] == 3
    assert report["totals"]["amount"]["reconciles"] is True
    assert "reconciles" in checks.format_report(report)


def test_compare_reports_nulls_types_and_duplicates() -> None:
    before = _orders()
    after = _orders()
    after["amount"] = after["amount"].astype(object)
    after.loc[1, "region"] = None
    after = pd.concat([after, after.iloc[[0]]], ignore_index=True)
    report = checks.compare_frames(before, after)
    assert report["nulls_introduced"] == {"region": 1}
    assert report["dtype_changes"]["amount"] == ("float64", "object")
    assert report["duplicate_rows_before"] == 0
    assert report["duplicate_rows_after"] == 1


def test_compare_uncheckable_requests_say_so() -> None:
    before = _orders()
    report = checks.compare_frames(
        before, before, join_keys=["missing_key"], total_columns=["region", "gone"]
    )
    keys = report["join_keys"]
    assert keys is not None and keys["status"] == "not_checked"
    assert report["totals"]["region"]["status"] == "not_checked"
    assert report["totals"]["gone"]["status"] == "not_checked"
    text = checks.format_report(report)
    assert text.count("not checked") == 3


def test_format_report_is_deterministic() -> None:
    before = _orders()
    after = before.assign(extra=1)
    report = checks.compare_frames(before, after, total_columns=["amount"])
    assert checks.format_report(report, "a", "b") == checks.format_report(report, "a", "b")


# ---------------------------------------------------------------------------
# skill.py: the verify_transform handler, end to end through a fake runtime
# that executes the composed script the way the sandbox would.
# ---------------------------------------------------------------------------


class _FakeWorkspace:
    def __init__(self, root: Path) -> None:
        self._root = root

    def get_relative_data_file_path(self, name: str) -> str:
        path = f"data/{name}.parquet"
        if not (self._root / path).exists():
            raise KeyError(f"unknown table {name!r}")
        return path


class _FakeRuntime:
    """Executes the handler's script in-process at the workspace root and
    captures stdout — the observable contract of ``run_explore_code``."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def run_explore_code(self, code: str, input_tables: list) -> dict:
        buffer = io.StringIO()
        previous = os.getcwd()
        try:
            os.chdir(self._root)
            with contextlib.redirect_stdout(buffer):
                exec(compile(code, "<verify_transform>", "exec"), {"__name__": "__main__"})
        except Exception as exc:  # noqa: BLE001 - mirror the sandbox error shape
            return {"status": "error", "error": str(exc), "stdout": buffer.getvalue()}
        finally:
            os.chdir(previous)
        return {"status": "ok", "stdout": buffer.getvalue()}


def _ctx(tmp_path: Path) -> SkillContext:
    (tmp_path / "data").mkdir()
    _orders().to_parquet(tmp_path / "data" / "orders.parquet")
    joined = pd.DataFrame(
        {
            "order_id": [1, 2, 2, 3, 4],
            "customer_id": [10, 11, 11, 12, 13],
            "amount": [100.0, 200.0, 200.0, 300.0, 400.0],
            "region": ["N", "S", "S", "N", "W"],
        }
    )
    joined.to_parquet(tmp_path / "data" / "orders_joined.parquet")
    return SkillContext(
        client=None,
        workspace=_FakeWorkspace(tmp_path),
        runtime=_FakeRuntime(tmp_path),
        payload={"input_tables": []},
    )


def test_verify_transform_handler_reports_fanout(tmp_path: Path) -> None:
    skill = get_skill()
    result = skill.handle_tool(
        "verify_transform",
        {
            "before_table": "orders",
            "after_table": "orders_joined",
            "join_keys": ["customer_id"],
            "total_columns": ["amount"],
        },
        _ctx(tmp_path),
    )
    assert "rows: 4 → 5 (+1)" in result.text
    assert "possible fan-out" in result.text
    assert "DOES NOT RECONCILE" in result.text


def test_verify_transform_handler_unknown_table(tmp_path: Path) -> None:
    skill = get_skill()
    result = skill.handle_tool(
        "verify_transform",
        {"before_table": "nope", "after_table": "orders"},
        _ctx(tmp_path),
    )
    assert "could not resolve" in result.text
    assert "not verified" in result.text


def test_verify_transform_handler_without_runtime() -> None:
    skill = get_skill()
    ctx = SkillContext(client=None, workspace=None, runtime=None)
    result = skill.handle_tool(
        "verify_transform",
        {"before_table": "a", "after_table": "b"},
        ctx,
    )
    assert "not verified" in result.text


def test_verify_transform_handler_rejects_unknown_tool(tmp_path: Path) -> None:
    skill = get_skill()
    result = skill.handle_tool("other", {}, _ctx(tmp_path))
    assert "no tool 'other'" in result.text
