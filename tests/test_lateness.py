import datetime as dt

import duckdb
import pytest

from commerce_platform.cli import main
from commerce_platform.lateness import LatenessError, format_split, split


def test_late_deliveries_are_split_by_the_handover() -> None:
    rows = [(False, False, 5.0)] * 90 + [(False, True, 9.0)] * 6 + [(True, True, 6.0)] * 2
    rows += [(True, False, 4.0)] * 2
    result = split(rows)
    assert (result.orders, result.late) == (100, 8)
    assert (result.on_time_handover.orders, result.on_time_handover.late) == (96, 6)
    assert (result.late_handover.orders, result.late_handover.late) == (4, 2)
    assert result.late_after_late_handover == 0.25
    assert result.on_time_handover.carrier_days == 5.0
    assert result.late_handover.carrier_days == 5.0  # median of 6, 6, 4, 4


def test_rows_delivered_before_the_handover_are_left_out_and_counted() -> None:
    rows = [(False, False, 3.0), (True, True, 2.0), (False, True, -1.0)]
    result = split(rows)
    assert result.orders == 2 and result.handover_before_delivery_broken == 1
    assert "1 orders recorded as delivered before" in format_split(result)


def test_both_kinds_of_handover_are_needed() -> None:
    with pytest.raises(LatenessError):
        split([(False, False, 3.0)])
    with pytest.raises(LatenessError):
        split([])


def test_the_report_and_the_command(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    text = format_split(split([(False, False, 5.0)] * 3 + [(True, True, 8.0)]))
    lines = text.splitlines()
    assert lines[0] == "4 delivered orders with both dates; 1 arrived late"
    assert lines[3].split() == ["on", "time", "3", "0.0%", "5.0d"]
    assert (
        lines[-1]
        == "100.0% of late deliveries were handed over late; 0.0% were handed over on time."
    )

    path = tmp_path / "wh.duckdb"
    con = duckdb.connect(str(path))
    con.execute("create schema marts")
    con.execute(
        "create table marts.fct_orders (handed_to_carrier_at timestamp, delivered_at timestamp, "
        "shipped_late boolean, delivered_late boolean)"
    )
    start = dt.datetime(2018, 1, 1)
    for i in range(10):
        con.execute(
            "insert into marts.fct_orders values (?, ?, ?, ?)",
            [start, start + dt.timedelta(days=4 + i % 3), i % 5 == 0, i % 4 == 0],
        )
    con.execute("insert into marts.fct_orders values (?, null, false, null)", [start])
    con.close()
    assert main(["lateness", "--database", str(path)]) == 0
    assert capsys.readouterr().out.startswith("10 delivered orders with both dates;")
    assert main(["lateness", "--database", str(tmp_path / "none.duckdb")]) == 2


def test_regions_are_sorted_by_late_share_and_small_ones_dropped() -> None:
    from commerce_platform.lateness import by_region, format_regions

    rows = [("SP", False, False, 4.0)] * 9 + [("SP", True, True, 6.0)]
    rows += [("MA", False, True, 15.0)] * 3 + [("MA", False, False, 14.0)]
    rows += [("AC", False, True, 20.0), ("MA", False, True, -1.0)]
    regions = by_region(rows, min_orders=2)
    assert [r.name for r in regions] == ["MA", "SP"]
    ma, sp = regions
    assert (ma.orders, ma.late, ma.late_after_late_handover, ma.carrier_days) == (4, 3, 0, 15.0)
    assert (sp.orders, sp.late, sp.late_after_late_handover) == (10, 1, 1)
    table = format_regions(regions).splitlines()
    assert table[1].split() == ["MA", "4", "75.0%", "0.0%", "15.0d"]
    with pytest.raises(LatenessError, match="no region has 50"):
        by_region(rows, min_orders=50)


def test_months_come_in_date_order_with_the_month_label() -> None:
    from commerce_platform.lateness import by_month, format_regions

    rows = [("2018-03", False, True, 12.0)] * 2 + [("2017-11", True, True, 9.0)] * 2
    rows += [("2016-10", False, False, 3.0)]
    months = by_month(rows, min_orders=2)
    assert [m.name for m in months] == ["2017-11", "2018-03"]
    table = format_regions(months, "month").splitlines()
    assert table[0].startswith("month") and table[-1].endswith(
        "the month's late deliveries handed over late"
    )


def test_routes_run_against_a_small_warehouse(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "wh.duckdb"
    con = duckdb.connect(str(path))
    con.execute("create schema marts")
    con.execute(
        "create table marts.fct_orders (order_id text, customer_unique_id text, "
        "handed_to_carrier_at timestamp, delivered_at timestamp, shipped_late boolean, "
        "delivered_late boolean)"
    )
    con.execute("create table marts.dim_customers (customer_unique_id text, state text)")
    con.execute("create table marts.fct_order_items (order_id text, seller_state text)")
    con.execute("insert into marts.dim_customers values ('near', 'SP'), ('far', 'RJ')")
    start = dt.datetime(2018, 1, 1)
    for i in range(6):
        customer = "far" if i % 2 else "near"
        con.execute(
            "insert into marts.fct_orders values (?, ?, ?, ?, ?, ?)",
            [f"o{i}", customer, start, start + dt.timedelta(days=3 + 6 * (i % 2)), i == 1, i == 1],
        )
        con.execute("insert into marts.fct_order_items values (?, 'SP')", [f"o{i}"])
    # An order from two seller states has no single route and is left out.
    con.execute(
        "insert into marts.fct_orders values ('o9', 'near', ?, ?, false, true)", [start, start]
    )
    con.execute("insert into marts.fct_order_items values ('o9', 'SP'), ('o9', 'MG')")
    con.close()
    assert main(["lateness", "--database", str(path), "--by-route", "--min-orders", "3"]) == 0
    table = capsys.readouterr().out.split("\n\n")[-1].splitlines()
    assert table[0].startswith("route")
    assert table[1].split()[:6] == ["SP", "->", "RJ", "3", "33.3%", "100.0%"]
    assert table[2].split()[:6] == ["SP", "->", "SP", "3", "0.0%", "0.0%"]
    assert table[-1] == (
        "1 delivered orders from sellers in more than one state have no single route "
        "and are left out"
    )


def test_the_empty_split_names_what_it_was_grouping() -> None:
    from commerce_platform.lateness import by_month, by_region

    with pytest.raises(LatenessError, match="no month has 5 delivered orders"):
        by_month([("2018-01", False, True, 3.0)], min_orders=5)
    with pytest.raises(LatenessError, match="no route has 5 delivered orders"):
        by_region([("SP -> RJ", False, True, 3.0)], min_orders=5, label="route")
