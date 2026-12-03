"""How much slack is in the delivery promise, and what would a tighter one cost?

The causal study found that customers judge a delivery against the date they were
promised. That makes the promise a lever: promise later and fewer orders are late, but
the wait looks longer at checkout. This module measures where the marketplace sits on
that trade and what one alternative rule would have done.

Two tables:

1. **As it is.** Per customer state: the median days promised, the median days it
   took, and the share of orders that arrived late.
2. **A rule tested out of sample.** "Promise the number of days within which a given
   share of past orders to that state arrived." The rule is fitted on orders bought
   before a cutoff date and judged only on orders bought after it, per state, because
   a rule fitted and judged on the same orders hits its target by construction.

The second table is a backtest of a promise rule, not a forecast of what customers
would have done: a shorter promise might have changed who ordered and what they bought,
and nothing in this data can say.
"""

from __future__ import annotations

import datetime as dt
import itertools
import math
import statistics
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

DELIVERIES_SQL = """
select c.state,
       o.purchased_at,
       date_diff('day', o.purchased_at, o.estimated_delivery_at) as promised_days,
       date_diff('day', o.purchased_at, o.delivered_at) as actual_days
from marts.fct_orders o
join marts.dim_customers c on c.customer_unique_id = o.customer_unique_id
where o.delivered_at is not null and o.estimated_delivery_at is not null
"""


class PromiseError(ValueError):
    """The deliveries cannot answer the question."""


@dataclass(frozen=True)
class Delivery:
    state: str
    purchased: dt.datetime
    promised_days: int
    actual_days: int

    @property
    def late(self) -> bool:
        return self.actual_days > self.promised_days


@dataclass(frozen=True)
class StateRow:
    state: str
    orders: int
    promised: float  # median days promised
    actual: float  # median days taken
    late_share: float


@dataclass(frozen=True)
class Backtest:
    coverage: float  # the share of past orders the rule promises to cover
    cutoff: dt.datetime
    orders: int  # orders after the cutoff, in states the rule could be fitted for
    promised_now: float  # median days promised to those orders as it was
    late_now: float
    promised_rule: float  # median days the rule would have promised them
    late_rule: float


def deliveries(rows: Iterable[tuple[str, dt.datetime, int, int]]) -> list[Delivery]:
    found = [Delivery(*row) for row in rows]
    if not found:
        raise PromiseError("there are no delivered orders")
    return found


def by_state(found: Sequence[Delivery], *, min_orders: int = 500) -> list[StateRow]:
    """One row per state with at least ``min_orders`` orders, largest first, then a row
    named ``all`` for every delivery."""
    groups: dict[str, list[Delivery]] = defaultdict(list)
    for delivery in found:
        groups[delivery.state].append(delivery)

    def row(name: str, group: Sequence[Delivery]) -> StateRow:
        return StateRow(
            name,
            len(group),
            statistics.median(d.promised_days for d in group),
            statistics.median(d.actual_days for d in group),
            sum(d.late for d in group) / len(group),
        )

    rows = [row(state, group) for state, group in groups.items() if len(group) >= min_orders]
    rows.sort(key=lambda r: (-r.orders, r.state))
    return [*rows, row("all", found)]


def _quantile(values: Sequence[int], share: float) -> int:
    """The smallest value that at least ``share`` of ``values`` do not exceed."""
    ordered = sorted(values)
    return ordered[max(math.ceil(share * len(ordered)) - 1, 0)]


def backtest(
    found: Sequence[Delivery],
    coverage: float = 0.9,
    *,
    cutoff: dt.datetime | None = None,
    min_history: int = 200,
) -> Backtest:
    """Fit "promise the ``coverage`` quantile of past delivery days, per state" on orders
    bought before ``cutoff`` and judge it on those bought after.

    ``cutoff`` defaults to the date that leaves the later half of the orders to judge
    on. States with fewer than ``min_history`` earlier orders get no rule and their later
    orders are left out of both sides of the comparison.
    """
    if not 0 < coverage < 1:
        raise PromiseError("coverage must be between 0 and 1")
    if cutoff is None:
        cutoff = sorted(d.purchased for d in found)[len(found) // 2]
    history: dict[str, list[int]] = defaultdict(list)
    for delivery in found:
        if delivery.purchased < cutoff:
            history[delivery.state].append(delivery.actual_days)
    rule = {
        state: _quantile(days, coverage)
        for state, days in history.items()
        if len(days) >= min_history
    }
    judged = [d for d in found if d.purchased >= cutoff and d.state in rule]
    if not judged:
        raise PromiseError("no state has enough orders on both sides of the cutoff")
    return Backtest(
        coverage,
        cutoff,
        len(judged),
        statistics.median(d.promised_days for d in judged),
        sum(d.late for d in judged) / len(judged),
        statistics.median(rule[d.state] for d in judged),
        sum(d.actual_days > rule[d.state] for d in judged) / len(judged),
    )


@dataclass(frozen=True)
class StateRule:
    state: str
    orders: int  # orders after the cutoff
    promised_now: float  # median days promised to them as it was
    late_now: float
    rule_days: int  # what the rule would have promised every order to this state
    late_rule: float


def backtest_by_state(
    found: Sequence[Delivery],
    coverage: float = 0.95,
    *,
    cutoff: dt.datetime | None = None,
    min_history: int = 200,
) -> list[StateRule]:
    """The same out-of-sample test as :func:`backtest`, one row per state, largest first.

    The overall figure hides who pays for it. A rule can cut lateness in total by
    promising a few states much later and most states sooner, and this shows which.
    """
    if not 0 < coverage < 1:
        raise PromiseError("coverage must be between 0 and 1")
    if cutoff is None:
        cutoff = sorted(d.purchased for d in found)[len(found) // 2]
    history: dict[str, list[int]] = defaultdict(list)
    later: dict[str, list[Delivery]] = defaultdict(list)
    for delivery in found:
        if delivery.purchased < cutoff:
            history[delivery.state].append(delivery.actual_days)
        else:
            later[delivery.state].append(delivery)
    rows = []
    for state, days in history.items():
        judged = later.get(state, [])
        if len(days) < min_history or not judged:
            continue
        promise = _quantile(days, coverage)
        rows.append(
            StateRule(
                state,
                len(judged),
                statistics.median(d.promised_days for d in judged),
                sum(d.late for d in judged) / len(judged),
                promise,
                sum(d.actual_days > promise for d in judged) / len(judged),
            )
        )
    if not rows:
        raise PromiseError("no state has enough orders on both sides of the cutoff")
    return sorted(rows, key=lambda r: (-r.orders, r.state))


def format_by_state(rows: Sequence[StateRule], coverage: float, *, top: int = 10) -> str:
    lines = [
        f"The {coverage:.0%} rule by state, on orders after the cutoff "
        f"(the {min(top, len(rows))} largest of {len(rows)} states):",
        f"{'state':<6}{'orders':>8}{'promised':>10}{'late':>8}{'rule':>7}{'late':>8}{'change':>8}",
    ]
    for r in rows[:top]:
        lines.append(
            f"{r.state:<6}{r.orders:>8,}{r.promised_now:>9.0f}d{r.late_now:>8.1%}"
            f"{r.rule_days:>6}d{r.late_rule:>8.1%}{r.rule_days - r.promised_now:>+7.0f}d"
        )
    sooner = sum(r.rule_days < r.promised_now for r in rows)
    lines.append(
        f"The rule promises sooner than the real median in {sooner} of {len(rows)} states "
        f"and later in {sum(r.rule_days > r.promised_now for r in rows)}."
    )
    return "\n".join(lines)


@dataclass(frozen=True)
class FrontierPoint:
    coverage: float
    mean_promise: float  # days promised, averaged over the judged orders
    late: float


@dataclass(frozen=True)
class Frontier:
    orders: int
    actual_mean_promise: float
    actual_late: float
    points: tuple[FrontierPoint, ...]
    late_at_actual_length: float  # the rule's lateness at the real mean promise, interpolated


def frontier(
    found: Sequence[Delivery],
    coverages: Sequence[float] = (0.80, 0.85, 0.90, 0.925, 0.95, 0.975, 0.99),
    *,
    cutoff: dt.datetime | None = None,
    min_history: int = 200,
) -> Frontier:
    """Lateness against promise length for the per-state rule, next to the real promises.

    The by-state table showed that a median can hide a longer promise. This compares on
    the mean days promised over the same later orders, which cannot: if the rule's curve
    passes below the real point at the real mean length, the per-state rule is better
    calibrated; if it passes through or above it, lower lateness only comes from
    promising later.
    """
    if cutoff is None:
        cutoff = sorted(d.purchased for d in found)[len(found) // 2]
    history: dict[str, list[int]] = defaultdict(list)
    for delivery in found:
        if delivery.purchased < cutoff:
            history[delivery.state].append(delivery.actual_days)
    states = {state for state, days in history.items() if len(days) >= min_history}
    judged = [d for d in found if d.purchased >= cutoff and d.state in states]
    if not judged:
        raise PromiseError("no state has enough orders on both sides of the cutoff")
    points = []
    for coverage in sorted(coverages):
        if not 0 < coverage < 1:
            raise PromiseError("coverage must be between 0 and 1")
        rule = {state: _quantile(history[state], coverage) for state in states}
        points.append(
            FrontierPoint(
                coverage,
                statistics.fmean(rule[d.state] for d in judged),
                sum(d.actual_days > rule[d.state] for d in judged) / len(judged),
            )
        )
    actual_mean = statistics.fmean(d.promised_days for d in judged)
    actual_late = sum(d.late for d in judged) / len(judged)
    return Frontier(
        len(judged), actual_mean, actual_late, tuple(points), _late_at(points, actual_mean)
    )


def _late_at(points: Sequence[FrontierPoint], length: float) -> float:
    """The rule's lateness at a mean promise of ``length`` days, by linear interpolation
    between the two nearest points; the nearest end if ``length`` is outside them."""
    ordered = sorted(points, key=lambda p: p.mean_promise)
    if length <= ordered[0].mean_promise:
        return ordered[0].late
    for low, high in itertools.pairwise(ordered):
        if length <= high.mean_promise:
            span = high.mean_promise - low.mean_promise
            share = (length - low.mean_promise) / span if span else 0.0
            return low.late + share * (high.late - low.late)
    return ordered[-1].late


def format_frontier(result: Frontier) -> str:
    lines = [
        f"Lateness against the mean days promised, on the {result.orders:,} orders after the "
        "cutoff:",
        f"{'promise':<34}{'mean promise':>13}{'late':>8}",
    ]
    for p in result.points:
        label = f"{p.coverage:.1%} of past orders to the state"
        lines.append(f"{label:<34}{p.mean_promise:>12.1f}d{p.late:>8.1%}")
    lines += [
        f"{'as it was':<34}{result.actual_mean_promise:>12.1f}d{result.actual_late:>8.1%}",
        f"At the real mean promise of {result.actual_mean_promise:.1f} days the rule would be "
        f"late {result.late_at_actual_length:.1%} of the time, against {result.actual_late:.1%}.",
    ]
    return "\n".join(lines)


def format_report(rows: Sequence[StateRow], tests: Sequence[Backtest]) -> str:
    lines = [
        f"{'state':<6}{'orders':>8}{'promised':>10}{'took':>7}{'slack':>7}{'late':>8}",
    ]
    for r in rows:
        lines.append(
            f"{r.state:<6}{r.orders:>8,}{r.promised:>9.0f}d{r.actual:>6.0f}d"
            f"{r.promised - r.actual:>6.0f}d{r.late_share:>8.1%}"
        )
    if tests:
        first = tests[0]
        lines += [
            "",
            f"Rule fitted on orders before {first.cutoff:%Y-%m-%d}, judged on the "
            f"{first.orders:,} orders after it:",
            f"{'promise':<34}{'median promise':>15}{'late':>8}",
            f"{'as it was':<34}{first.promised_now:>14.0f}d{first.late_now:>8.1%}",
        ]
        for t in tests:
            label = f"{t.coverage:.0%} of past orders to the state"
            lines.append(f"{label:<34}{t.promised_rule:>14.0f}d{t.late_rule:>8.1%}")
    return "\n".join(lines)
