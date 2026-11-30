"""Do customers come back? Repeat purchase by acquisition cohort.

A cohort is the customers whose first order fell in the same calendar month. For each
cohort this module reports the share who had ordered again within 1, 3, 6 and 12 months
of that first order.

Two details decide whether the numbers mean anything:

- **Elapsed time, not calendar months.** "Within 3 months" means a second order at most
  90 days after the first, measured for each customer from their own first order.
  Counting calendar months instead would give a customer who first bought on the 30th
  one day of their "first month".
- **Censoring.** A customer acquired two months before the data ends cannot yet have
  come back "within 6 months". A cohort is given a value for a horizon only if every
  customer in it had the full horizon to come back: the cohort's month must end at
  least that many days before the last order in the data. Otherwise the cell is empty.
  Filling it in would make recent cohorts look worse than old ones for no reason other
  than their age.

Orders are counted whatever their status. A cancelled second order is still a customer
who came back to buy.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

HORIZONS = (30, 90, 180, 365)  # days after the first order

ORDERS_SQL = "select customer_unique_id, purchased_at from marts.fct_orders"


class CohortError(ValueError):
    """The orders cannot be turned into cohorts."""


@dataclass(frozen=True)
class Cohort:
    month: dt.date  # first day of the acquisition month
    customers: int
    returned: tuple[int | None, ...]  # per horizon; None where the horizon is not yet observable

    def rate(self, index: int) -> float | None:
        count = self.returned[index]
        return None if count is None else count / self.customers


@dataclass(frozen=True)
class Retention:
    horizons: tuple[int, ...]
    cohorts: tuple[Cohort, ...]
    last_order: dt.datetime
    customers: int
    repeat_customers: int  # ordered more than once at any time in the data

    def overall(self, index: int) -> tuple[int, int] | None:
        """(returned, customers) over the cohorts that can be observed at this horizon."""
        seen = [c for c in self.cohorts if c.returned[index] is not None]
        if not seen:
            return None
        return sum(c.returned[index] or 0 for c in seen), sum(c.customers for c in seen)


def _month_end(month: dt.date) -> dt.datetime:
    following = dt.date(month.year + month.month // 12, month.month % 12 + 1, 1)
    return dt.datetime.combine(following, dt.time())


def retention(
    orders: Iterable[tuple[str, dt.datetime]], horizons: Sequence[int] = HORIZONS
) -> Retention:
    """Cohort repeat-purchase counts from (customer, purchase time) pairs."""
    if not horizons or any(h <= 0 for h in horizons) or list(horizons) != sorted(set(horizons)):
        raise CohortError("horizons must be positive numbers of days in increasing order")
    by_customer: dict[str, list[dt.datetime]] = defaultdict(list)
    for customer, purchased in orders:
        if customer is None or purchased is None:
            raise CohortError("an order has no customer or no purchase time")
        by_customer[customer].append(purchased)
    if not by_customer:
        raise CohortError("there are no orders")
    last = max(max(times) for times in by_customer.values())

    sizes: dict[dt.date, int] = defaultdict(int)
    back: dict[dt.date, list[int]] = defaultdict(lambda: [0] * len(horizons))
    repeat = 0
    for times in by_customer.values():
        times.sort()
        first = times[0]
        month = first.date().replace(day=1)
        sizes[month] += 1
        if len(times) > 1:
            repeat += 1
            gap = times[1] - first
            for index, days in enumerate(horizons):
                if gap <= dt.timedelta(days=days):
                    back[month][index] += 1

    cohorts = tuple(
        Cohort(
            month,
            sizes[month],
            tuple(
                back[month][index] if _month_end(month) + dt.timedelta(days=days) <= last else None
                for index, days in enumerate(horizons)
            ),
        )
        for month in sorted(sizes)
    )
    return Retention(tuple(horizons), cohorts, last, len(by_customer), repeat)


def format_retention(result: Retention, *, min_customers: int = 100) -> str:
    """A table of cohorts with at least ``min_customers``, then the overall rates."""
    head = "".join(f"{'within ' + str(h) + 'd':>13}" for h in result.horizons)
    lines = [
        f"{result.customers:,} customers, {result.repeat_customers:,} ordered more than once "
        f"({result.repeat_customers / result.customers:.1%}); "
        f"data ends {result.last_order:%Y-%m-%d}",
        "",
        f"{'first order':<12}{'customers':>10}{head}",
    ]
    shown = [c for c in result.cohorts if c.customers >= min_customers]
    for cohort in shown:
        cells = "".join(
            f"{'' if cohort.rate(i) is None else format(cohort.rate(i), '.2%'):>13}"
            for i in range(len(result.horizons))
        )
        lines.append(f"{cohort.month:%Y-%m}     {cohort.customers:>10,}{cells}")
    hidden = len(result.cohorts) - len(shown)
    if hidden:
        lines.append(f"({hidden} cohorts with fewer than {min_customers} customers are not listed)")
    lines += ["", "All cohorts old enough to be observed at each horizon:"]
    for index, days in enumerate(result.horizons):
        total = result.overall(index)
        if total is None:
            lines.append(f"  within {days} days: no cohort is old enough")
        else:
            returned, customers = total
            lines.append(
                f"  within {days} days: {returned / customers:.2%} "
                f"({returned:,} of {customers:,} customers)"
            )
    return "\n".join(lines)
