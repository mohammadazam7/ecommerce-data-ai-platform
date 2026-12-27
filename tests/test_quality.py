from pathlib import Path

import duckdb
import pytest

from commerce_platform.cli import main
from commerce_platform.quality import (
    Check,
    ChecksError,
    format_outcomes,
    load_checks,
    parse_checks,
    run_checks,
)

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def warehouse(tmp_path: Path) -> Path:
    path = tmp_path / "wh.duckdb"
    connection = duckdb.connect(str(path))
    connection.execute("create schema marts")
    connection.execute(
        "create table marts.orders as select * from (values "
        "('o1', 10.0, true), ('o2', 20.0, false), ('o3', null, false), ('o4', 40.0, false)"
        ") as t(order_id, value, late)"
    )
    connection.close()
    return path


def test_a_value_inside_its_bounds_passes_and_outside_fails(warehouse: Path) -> None:
    checks = [
        Check("rows", "select count(*) from marts.orders", min=4, max=4),
        Check(
            "late share", "select avg(late::int) from marts.orders", max=0.2, why="too many late"
        ),
        Check("null values", "select count(*) - count(value) from marts.orders", max=0),
        Check("total", "select sum(value) from marts.orders", min=50),
    ]
    rows, late, nulls, total = run_checks(warehouse, checks)
    assert (rows.value, rows.passed, rows.expected) == (4.0, True, "4")
    assert (late.value, late.passed, late.expected) == (0.25, False, "at most 0.2")
    assert (nulls.value, nulls.passed) == (1.0, False)
    assert (total.value, total.passed, total.expected) == (70.0, True, "at least 50")


def test_bounds_are_inclusive(warehouse: Path) -> None:
    low, high = run_checks(
        warehouse,
        [
            Check("at the minimum", "select 4", min=4),
            Check("at the maximum", "select 0.25", min=0.1, max=0.25),
        ],
    )
    assert low.passed and high.passed and high.expected == "0.1 to 0.25"


@pytest.mark.parametrize(
    ("sql", "problem"),
    [
        ("select count(*) from marts.missing", "query failed"),
        ("select 1, 2", "one row with one column"),
        ("select value from marts.orders", "one row with one column"),
        ("select null", "returned null"),
        ("select 'many'", "not a number"),
        ("select 'nan'::double", "NaN"),
    ],
)
def test_a_check_that_cannot_produce_a_number_fails_and_says_why(
    warehouse: Path, sql: str, problem: str
) -> None:
    (outcome,) = run_checks(warehouse, [Check("broken", sql, max=1)])
    assert not outcome.passed and outcome.value is None
    assert problem in outcome.problem


def test_checks_cannot_change_the_warehouse(warehouse: Path) -> None:
    (outcome,) = run_checks(warehouse, [Check("sneaky", "delete from marts.orders", max=0)])
    assert not outcome.passed and "query failed" in outcome.problem
    connection = duckdb.connect(str(warehouse), read_only=True)
    assert connection.execute("select count(*) from marts.orders").fetchone() == (4,)
    connection.close()


def test_the_report_lists_every_check_and_explains_failures(warehouse: Path) -> None:
    outcomes = run_checks(
        warehouse,
        [
            Check("rows", "select count(*) from marts.orders", min=1000, why="a partial load"),
            Check("late share", "select avg(late::int) from marts.orders", max=0.5),
        ],
    )
    assert format_outcomes(outcomes).splitlines() == [
        "FAIL  rows: 4 (expected at least 1000)",
        "      a partial load",
        "pass  late share: 0.25 (expected at most 0.5)",
        "1 of 2 checks passed",
    ]


def test_the_checks_file_in_the_repository_loads() -> None:
    checks = load_checks(REPO / "quality" / "checks.toml")
    assert len(checks) == 11
    assert all(c.why for c in checks)
    assert checks[0].name == "every bronze order reaches the order fact"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "at least one"),
        ("check = 3", "at least one"),
        ('[[check]]\nname = "a"\n', "non-empty 'sql'"),
        ('[[check]]\nname = "a"\nsql = "select 1"\n', "needs a min, a max or both"),
        ('[[check]]\nname = "a"\nsql = "select 1"\nmin = 2\nmax = 1\n', "min above max"),
        ('[[check]]\nname = "a"\nsql = "select 1"\nmax = "big"\n', "max must be a number"),
        ('[[check]]\nname = "a"\nsql = "select 1"\nmax = true\n', "max must be a number"),
        ('[[check]]\nname = "a"\nsql = "select 1"\nmin = nan\n', "min must be a finite"),
        ('[[check]]\nname = "a"\nsql = "select 1"\nmax = inf\n', "max must be a finite"),
        ('[[check]]\nname = "a"\nsql = "select 1"\nmax = 1\nlevel = "warn"\n', "unknown keys"),
        (
            '[[check]]\nname = "a"\nsql = "select 1"\nmax = 1\n'
            '[[check]]\nname = "a"\nsql = "select 2"\nmax = 1\n',
            "names must be unique",
        ),
        ("[[check]\n", "not valid TOML"),
    ],
)
def test_a_malformed_checks_file_is_refused(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "checks.toml"
    path.write_text(text)
    with pytest.raises(ChecksError, match=message):
        load_checks(path)
    with pytest.raises(ChecksError, match="not a table"):
        parse_checks({"check": ["select 1"]})


def test_the_command_exits_with_the_result(
    warehouse: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = tmp_path / "good.toml"
    good.write_text(
        '[[check]]\nname = "rows"\nsql = "select count(*) from marts.orders"\nmin = 4\n'
    )
    bad = tmp_path / "bad.toml"
    bad.write_text('[[check]]\nname = "rows"\nsql = "select count(*) from marts.orders"\nmin = 5\n')
    assert main(["check", "--database", str(warehouse), "--checks", str(good)]) == 0
    assert "1 of 1 checks passed" in capsys.readouterr().out
    assert main(["check", "--database", str(warehouse), "--checks", str(bad)]) == 1
    assert "FAIL  rows: 4 (expected at least 5)" in capsys.readouterr().out
    assert main(["check", "--database", str(tmp_path / "none.duckdb"), "--checks", str(good)]) == 2
    assert "no warehouse" in capsys.readouterr().out
    assert main(["check", "--database", str(warehouse), "--checks", str(tmp_path / "x.toml")]) == 2
