import datetime as dt

import duckdb
import pytest

from commerce_platform.cli import main
from commerce_platform.promises import (
    Delivery,
    PromiseError,
    backtest,
    by_state,
    deliveries,
    format_report,
)

START = dt.datetime(2018, 1, 1)


def orders(state: str, days: list[int], promised: int, first_day: int = 0) -> list[Delivery]:
    """One order a day to ``state``, each taking the next number of days in ``days``."""
    return [
        Delivery(state, START + dt.timedelta(days=first_day + i), promised, taken)
        for i, taken in enumerate(days)
    ]


def test_each_state_gets_its_medians_and_its_late_share() -> None:
    found = orders("SP", [5, 6, 7, 30], promised=20) + orders("AM", [25, 26], promised=40)
    sp, am, everything = by_state(found, min_orders=1)
    assert (sp.state, sp.orders, sp.promised, sp.actual, sp.late_share) == ("SP", 4, 20, 6.5, 0.25)
    assert (am.state, am.orders, am.actual, am.late_share) == ("AM", 2, 25.5, 0.0)
    assert (everything.state, everything.orders) == ("all", 6)
    assert everything.late_share == pytest.approx(1 / 6)
    assert [r.state for r in by_state(found, min_orders=3)] == ["SP", "all"]


def test_arriving_on_the_promised_day_is_not_late() -> None:
    assert not Delivery("SP", START, 10, 10).late
    assert Delivery("SP", START, 10, 11).late


def test_the_rule_is_fitted_before_the_cutoff_and_judged_after_it() -> None:
    # 100 early orders taking 1 to 100 days, then 100 later orders that are all slower.
    early = orders("SP", list(range(1, 101)), promised=200)
    later = orders("SP", [95] * 100, promised=200, first_day=100)
    result = backtest([*early, *later], 0.9, min_history=50)
    assert result.cutoff == START + dt.timedelta(days=100) and result.orders == 100
    assert result.promised_rule == 90  # the 90th of the 100 early delivery times
    # Judged on the later orders only: every one of them takes longer than 90 days,
    # although the rule covered 90% of the orders it was fitted on.
    assert result.late_rule == 1.0
    assert (result.promised_now, result.late_now) == (200, 0.0)


def test_each_state_gets_its_own_promise() -> None:
    near = orders("SP", [5] * 60, promised=30) + orders("SP", [5] * 60, promised=30, first_day=60)
    far = orders("AM", [25] * 60, promised=30) + orders("AM", [25] * 60, promised=30, first_day=60)
    result = backtest([*near, *far], 0.9, cutoff=START + dt.timedelta(days=60), min_history=50)
    assert result.orders == 120
    assert result.promised_rule == 15  # the median of 60 promises of 5 and 60 of 25
    assert result.late_rule == 0.0 and result.promised_now == 30


def test_states_without_enough_history_are_left_out_of_both_sides() -> None:
    big = orders("SP", [5] * 60, promised=30) + orders("SP", [5] * 60, promised=30, first_day=60)
    small = orders("RR", [40] * 3, promised=30) + orders("RR", [40] * 3, promised=30, first_day=60)
    result = backtest([*big, *small], 0.9, cutoff=START + dt.timedelta(days=60), min_history=50)
    assert result.orders == 60 and result.late_now == 0.0
    with pytest.raises(PromiseError, match="enough orders on both sides"):
        backtest(small, 0.9, min_history=50)
    with pytest.raises(PromiseError, match="between 0 and 1"):
        backtest(big, 1.0)
    with pytest.raises(PromiseError, match="no delivered orders"):
        deliveries([])


def test_the_report_and_the_command(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    found = orders("SP", [5, 6, 7, 30] * 30, promised=20)
    text = format_report(by_state(found, min_orders=1), [backtest(found, 0.9, min_history=10)])
    lines = text.splitlines()
    assert lines[1].split() == ["SP", "120", "20d", "6d", "14d", "25.0%"]
    assert lines[6].split()[:3] == ["as", "it", "was"]
    assert lines[7].startswith("90% of past orders to the state")

    path = tmp_path / "wh.duckdb"
    connection = duckdb.connect(str(path))
    connection.execute("create schema marts")
    connection.execute(
        "create table marts.fct_orders (customer_unique_id varchar, purchased_at timestamp, "
        "estimated_delivery_at timestamp, delivered_at timestamp)"
    )
    connection.execute(
        "create table marts.dim_customers (customer_unique_id varchar, state varchar)"
    )
    for i, d in enumerate(orders("SP", [5, 6, 7, 30] * 150, promised=20)):
        connection.execute(
            "insert into marts.fct_orders values (?, ?, ?, ?)",
            [
                f"u{i}",
                d.purchased,
                d.purchased + dt.timedelta(days=d.promised_days),
                d.purchased + dt.timedelta(days=d.actual_days),
            ],
        )
        connection.execute("insert into marts.dim_customers values (?, 'SP')", [f"u{i}"])
    connection.execute(
        "insert into marts.fct_orders values ('x', '2018-01-01', '2018-01-09', null)"
    )
    connection.close()
    assert main(["promises", "--database", str(path)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[1].split()[:2] == ["SP", "600"]  # the undelivered order is not counted
    assert sum(line.endswith("of past orders to the state", 0, 31) for line in out) == 3
    assert main(["promises", "--database", str(tmp_path / "none.duckdb")]) == 2
