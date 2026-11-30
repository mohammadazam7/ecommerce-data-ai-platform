import datetime as dt

import duckdb
import pytest

from commerce_platform.cli import main
from commerce_platform.cohorts import CohortError, format_retention, retention


def at(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text)


ORDERS = [
    ("a", at("2018-01-05 10:00")),
    ("a", at("2018-01-20 09:00")),  # back after 15 days
    ("b", at("2018-01-31 23:00")),
    ("b", at("2018-04-15 12:00")),  # back after 74 days
    ("c", at("2018-01-10 08:00")),  # never back
    ("d", at("2018-02-01 00:00")),
    ("d", at("2018-08-20 00:00")),  # back after 200 days
    ("e", at("2018-07-03 15:00")),
    ("e", at("2018-07-04 15:00")),  # back after a day
    ("z", at("2018-08-31 12:00")),  # the last order in the data
]


def test_customers_are_grouped_by_the_month_of_their_first_order() -> None:
    result = retention(ORDERS)
    assert [(c.month, c.customers) for c in result.cohorts] == [
        (dt.date(2018, 1, 1), 3),
        (dt.date(2018, 2, 1), 1),
        (dt.date(2018, 7, 1), 1),
        (dt.date(2018, 8, 1), 1),
    ]
    assert (result.customers, result.repeat_customers) == (6, 4)
    assert result.last_order == at("2018-08-31 12:00")


def test_return_is_measured_in_days_from_each_customers_own_first_order() -> None:
    january = retention(ORDERS).cohorts[0]
    # b first ordered on the 31st and came back in April: 74 days, so not within 30.
    assert january.returned == (1, 2, 2, None)
    assert january.rate(0) == pytest.approx(1 / 3) and january.rate(3) is None


def test_a_cohort_too_young_for_a_horizon_has_no_value_there() -> None:
    result = retention(ORDERS)
    february, july, august = result.cohorts[1:]
    # February ends on Mar 1; 180 days later is Aug 28, before the data ends on Aug 31.
    assert february.returned == (0, 0, 0, None)
    # July ends on Aug 1; only the 30-day horizon fits before Aug 31.
    assert july.returned == (1, None, None, None)
    assert august.returned == (None, None, None, None)


def test_overall_rates_use_only_the_cohorts_observed_at_that_horizon() -> None:
    result = retention(ORDERS)
    assert result.overall(0) == (2, 5)  # January, February and July
    assert result.overall(1) == (2, 4)  # January and February
    assert result.overall(3) is None


def test_the_second_order_decides_not_a_later_one() -> None:
    orders = [("a", at("2017-01-01")), ("a", at("2017-06-01")), ("a", at("2017-01-03"))]
    orders.append(("z", at("2019-01-01")))
    assert retention(orders).cohorts[0].returned == (1, 1, 1, 1)


def test_bad_input_is_refused() -> None:
    with pytest.raises(CohortError, match="no orders"):
        retention([])
    with pytest.raises(CohortError, match="increasing order"):
        retention(ORDERS, horizons=(90, 30))
    with pytest.raises(CohortError, match="no customer or no purchase time"):
        retention([("a", None)])  # type: ignore[list-item]


def test_the_report_lists_cohorts_and_leaves_unobservable_cells_empty() -> None:
    text = format_retention(retention(ORDERS), min_customers=1)
    lines = text.splitlines()
    assert lines[0] == "6 customers, 4 ordered more than once (66.7%); data ends 2018-08-31"
    assert lines[3].split() == ["2018-01", "3", "33.33%", "66.67%", "66.67%"]
    assert lines[6].split() == ["2018-08", "1"]
    assert "  within 30 days: 40.00% (2 of 5 customers)" in lines
    assert "  within 365 days: no cohort is old enough" in lines
    short = format_retention(retention(ORDERS), min_customers=2)
    assert "(3 cohorts with fewer than 2 customers are not listed)" in short


def test_the_command_reads_orders_from_the_warehouse(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "wh.duckdb"
    connection = duckdb.connect(str(path))
    connection.execute("create schema marts")
    connection.execute(
        "create table marts.fct_orders (customer_unique_id varchar, purchased_at timestamp)"
    )
    connection.executemany("insert into marts.fct_orders values (?, ?)", ORDERS)
    connection.close()
    assert main(["cohorts", "--database", str(path), "--min-customers", "1"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("6 customers, 4 ordered more than once") and "2018-07" in out
    assert main(["cohorts", "--database", str(tmp_path / "none.duckdb")]) == 2
    assert "no warehouse" in capsys.readouterr().out
