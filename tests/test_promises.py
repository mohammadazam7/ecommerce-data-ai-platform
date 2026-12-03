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


def test_the_rule_by_state_shows_who_is_promised_sooner_and_who_later() -> None:
    from commerce_platform.promises import backtest_by_state, format_by_state

    near = orders("SP", [5] * 60, promised=30) + orders("SP", [5, 5, 5, 9] * 15, 30, first_day=60)
    far = orders("AM", [25] * 40 + [45] * 20, promised=30) + orders(
        "AM", [25, 45] * 20, promised=30, first_day=60
    )
    tiny = orders("RR", [9] * 3, promised=30) + orders("RR", [9] * 3, promised=30, first_day=60)
    cutoff = START + dt.timedelta(days=60)
    rows = backtest_by_state([*near, *far, *tiny], 0.95, cutoff=cutoff, min_history=50)
    assert [r.state for r in rows] == ["SP", "AM"]  # largest first, RR has too little history
    sp, am = rows
    assert (sp.orders, sp.rule_days, sp.promised_now, sp.late_now) == (60, 5, 30, 0.0)
    assert sp.late_rule == 0.25  # a quarter of the later orders took 9 days
    assert (am.rule_days, am.late_now, am.late_rule) == (45, 0.5, 0.0)

    # The per-state rows add up to the overall backtest on the same orders.
    overall = backtest([*near, *far, *tiny], 0.95, cutoff=cutoff, min_history=50)
    assert overall.orders == sum(r.orders for r in rows)
    late = sum(r.late_rule * r.orders for r in rows) / overall.orders
    assert overall.late_rule == pytest.approx(late)

    text = format_by_state(rows, 0.95)
    assert text.splitlines()[2].split() == ["SP", "60", "30d", "0.0%", "5d", "25.0%", "-25d"]
    assert text.endswith("sooner than the real median in 1 of 2 states and later in 1.")
    with pytest.raises(PromiseError, match="enough orders"):
        backtest_by_state(tiny, 0.95, min_history=50)


def test_the_frontier_compares_at_equal_mean_length() -> None:
    from commerce_platform.promises import FrontierPoint, _late_at, format_frontier, frontier

    # Before the cutoff: deliveries of 1 to 100 days. After: the same again, promised 60.
    early = orders("SP", list(range(1, 101)), promised=60)
    later = orders("SP", list(range(1, 101)), promised=60, first_day=100)
    result = frontier([*early, *later], (0.5, 0.8), min_history=50)
    assert result.orders == 100
    assert (result.actual_mean_promise, result.actual_late) == (60.0, 0.4)
    assert [(p.coverage, p.mean_promise, p.late) for p in result.points] == [
        (0.5, 50.0, 0.5),
        (0.8, 80.0, 0.2),
    ]
    # Sixty days lies a third of the way from 50 to 80, so lateness is a third of the
    # way from 50% to 20%: the same as the real promise, as it must be for this data.
    assert result.late_at_actual_length == pytest.approx(0.4)
    text = format_frontier(result)
    assert text.endswith("the rule would be late 40.0% of the time, against 40.0%.")
    assert "as it was" in text.splitlines()[-2]

    points = [FrontierPoint(0.5, 10.0, 0.5), FrontierPoint(0.9, 20.0, 0.1)]
    assert _late_at(points, 5.0) == 0.5 and _late_at(points, 99.0) == 0.1
    assert _late_at(points, 15.0) == pytest.approx(0.3)
    with pytest.raises(PromiseError, match="between 0 and 1"):
        frontier([*early, *later], (1.5,), min_history=50)
    with pytest.raises(PromiseError, match="enough orders"):
        frontier(early[:10], min_history=50)
