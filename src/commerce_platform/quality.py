"""Data quality checks on the warehouse: one number per check, with the range it must be in.

dbt tests say whether the models are built correctly: keys are unique, references
resolve. They do not say whether the data is plausible today. A load that silently
dropped a third of the orders passes every key test. The checks here are about the
values: how many rows, what share is missing, whether two tables that should agree do.

A check is a SQL query that returns a single number and the bounds that number must stay
within. They are declared in a TOML file, so adding one is a few lines and no code:

    [[check]]
    name = "late share of delivered orders"
    sql = "select avg(delivered_late::int) from marts.fct_orders where delivered_late is not null"
    min = 0.02
    max = 0.20
    why = "outside this range the delivery timestamps or the promise dates are wrong"

A check with a query that fails, or that returns no number, fails; it is never skipped.
"""

from __future__ import annotations

import math
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb


class ChecksError(ValueError):
    """The checks file is malformed."""


@dataclass(frozen=True)
class Check:
    name: str
    sql: str
    min: float | None = None
    max: float | None = None
    why: str = ""

    def __post_init__(self) -> None:
        if self.min is None and self.max is None:
            raise ChecksError(f"check {self.name!r} needs a min, a max or both")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ChecksError(f"check {self.name!r} has min above max")


@dataclass(frozen=True)
class Outcome:
    check: Check
    value: float | None
    passed: bool
    problem: str = ""  # why there is no value, when there is none

    @property
    def expected(self) -> str:
        low, high = self.check.min, self.check.max
        if low is not None and high is not None:
            return f"{low:g}" if low == high else f"{low:g} to {high:g}"
        return f"at least {low:g}" if low is not None else f"at most {high:g}"


def _number(raw: Any, name: str, key: str) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise ChecksError(f"check {name!r}: {key} must be a number")
    value = float(raw)
    if not math.isfinite(value):
        # TOML allows nan and inf; a nan bound fails every value, and inf says nothing.
        raise ChecksError(f"check {name!r}: {key} must be a finite number, got {raw}")
    return value


def parse_checks(data: dict[str, Any]) -> list[Check]:
    raw = data.get("check")
    if not isinstance(raw, list) or not raw:
        raise ChecksError("the file needs at least one [[check]] table")
    checks = []
    for index, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            raise ChecksError(f"check {index} is not a table")
        for key in ("name", "sql"):
            if not isinstance(entry.get(key), str) or not entry[key].strip():
                raise ChecksError(f"check {index} needs a non-empty {key!r}")
        unknown = set(entry) - {"name", "sql", "min", "max", "why"}
        if unknown:
            raise ChecksError(f"check {entry['name']!r} has unknown keys: {sorted(unknown)}")
        name = entry["name"]
        checks.append(
            Check(
                name=name,
                sql=entry["sql"],
                min=_number(entry.get("min"), name, "min"),
                max=_number(entry.get("max"), name, "max"),
                why=str(entry.get("why", "")),
            )
        )
    names = [c.name for c in checks]
    if len(set(names)) != len(names):
        raise ChecksError("check names must be unique")
    return checks


def load_checks(path: Path) -> list[Check]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise ChecksError(f"{path} is not valid TOML: {error}") from error
    return parse_checks(data)


def run_check(connection: duckdb.DuckDBPyConnection, check: Check) -> Outcome:
    try:
        rows = connection.execute(check.sql).fetchall()
    except duckdb.Error as error:
        return Outcome(check, None, False, f"query failed: {str(error).splitlines()[0]}")
    if len(rows) != 1 or len(rows[0]) != 1:
        return Outcome(check, None, False, "the query must return one row with one column")
    raw = rows[0][0]
    if raw is None:
        return Outcome(check, None, False, "the query returned null")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return Outcome(check, None, False, f"the query returned {raw!r}, not a number")
    if math.isnan(value):
        return Outcome(check, None, False, "the query returned NaN")
    above = check.min is None or value >= check.min
    below = check.max is None or value <= check.max
    return Outcome(check, value, above and below)


def run_checks(warehouse: Path, checks: Sequence[Check]) -> list[Outcome]:
    """Run every check against a read-only connection, so a check can never change data."""
    if not warehouse.is_file():
        raise FileNotFoundError(f"no warehouse at {warehouse}")
    connection = duckdb.connect(str(warehouse), read_only=True)
    try:
        return [run_check(connection, check) for check in checks]
    finally:
        connection.close()


def format_outcomes(outcomes: Sequence[Outcome]) -> str:
    failed = [o for o in outcomes if not o.passed]
    lines = []
    for outcome in outcomes:
        mark = "pass" if outcome.passed else "FAIL"
        value = outcome.problem if outcome.value is None else f"{outcome.value:,.6g}"
        lines.append(f"{mark}  {outcome.check.name}: {value} (expected {outcome.expected})")
        if not outcome.passed and outcome.check.why:
            lines.append(f"      {outcome.check.why}")
    lines.append(f"{len(outcomes) - len(failed)} of {len(outcomes)} checks passed")
    return "\n".join(lines)
