"""Who made a late order late: the seller or the carrier?

A delivery has two legs. The seller must hand every item to the carrier by its ship-by
date; then the carrier takes it to the customer. ``fct_orders`` now carries both dates,
so a late delivery can be split by whether the seller was already late at the handover.

This is a split, not a blame: an order the seller handed over late can still have been
late because of the carrier, and the other way round. What it can say is how often a
late delivery started with a late handover, and how much more often orders handed over
late arrive late.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

LEGS_SQL = """
select shipped_late,
       delivered_late,
       date_diff('hour', handed_to_carrier_at, delivered_at) / 24.0 as carrier_days
from marts.fct_orders
where delivered_at is not null and shipped_late is not null
"""


STATE_SQL = """
select c.state,
       o.shipped_late,
       o.delivered_late,
       date_diff('hour', o.handed_to_carrier_at, o.delivered_at) / 24.0 as carrier_days
from marts.fct_orders o
join marts.dim_customers c using (customer_unique_id)
where o.delivered_at is not null and o.shipped_late is not null
"""


MONTH_SQL = """
select strftime(o.purchased_at, '%Y-%m') as month,
       o.shipped_late,
       o.delivered_late,
       date_diff('hour', o.handed_to_carrier_at, o.delivered_at) / 24.0 as carrier_days
from marts.fct_orders o
where o.delivered_at is not null and o.shipped_late is not null
"""


ROUTE_SQL = """
with sellers as (
    select order_id, min(seller_state) as seller_state, count(distinct seller_state) as states
    from marts.fct_order_items
    group by order_id
)
select s.seller_state || ' -> ' || c.state as route,
       o.shipped_late,
       o.delivered_late,
       date_diff('hour', o.handed_to_carrier_at, o.delivered_at) / 24.0 as carrier_days
from marts.fct_orders o
join sellers s using (order_id)
join marts.dim_customers c using (customer_unique_id)
where s.states = 1 and o.delivered_at is not null and o.shipped_late is not null
"""


MULTI_SELLER_STATE_SQL = """
select count(*)
from (
    select order_id
    from marts.fct_order_items
    group by order_id
    having count(distinct seller_state) > 1
) multi
join marts.fct_orders o using (order_id)
where o.delivered_at is not null and o.shipped_late is not null
"""


class LatenessError(ValueError):
    """The orders cannot be split."""


@dataclass(frozen=True)
class Leg:
    orders: int
    late: int  # delivered after the promised day
    carrier_days: float  # median days from handover to delivery


@dataclass(frozen=True)
class Split:
    on_time_handover: Leg
    late_handover: Leg
    handover_before_delivery_broken: int  # rows where the carrier "delivered" before handover

    @property
    def orders(self) -> int:
        return self.on_time_handover.orders + self.late_handover.orders

    @property
    def late(self) -> int:
        return self.on_time_handover.late + self.late_handover.late

    @property
    def late_after_late_handover(self) -> float:
        """The share of late deliveries whose handover was already late."""
        return self.late_handover.late / self.late if self.late else 0.0


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def split(rows: Iterable[tuple[bool, bool, float]]) -> Split:
    """Rows of (handed over late, delivered late, days from handover to delivery)."""
    groups: dict[bool, list[tuple[bool, float]]] = {False: [], True: []}
    broken = 0
    for shipped_late, delivered_late, carrier_days in rows:
        if carrier_days < 0:
            broken += 1  # recorded as delivered before it was handed over: left out
            continue
        groups[bool(shipped_late)].append((bool(delivered_late), float(carrier_days)))
    if not groups[False] or not groups[True]:
        raise LatenessError("need orders handed over both on time and late")

    def leg(rows: list[tuple[bool, float]]) -> Leg:
        return Leg(len(rows), sum(late for late, _ in rows), _median([d for _, d in rows]))

    return Split(leg(groups[False]), leg(groups[True]), broken)


def format_split(result: Split) -> str:
    on, off = result.on_time_handover, result.late_handover
    lines = [
        f"{result.orders:,} delivered orders with both dates; {result.late:,} arrived late",
        "",
        f"{'handover to carrier':<22}{'orders':>9}{'late':>8}{'carrier days':>14}",
        f"{'on time':<22}{on.orders:>9,}{on.late / on.orders:>8.1%}{on.carrier_days:>13.1f}d",
        f"{'after ship-by date':<22}{off.orders:>9,}{off.late / off.orders:>8.1%}"
        f"{off.carrier_days:>13.1f}d",
        "",
        f"{result.late_after_late_handover:.1%} of late deliveries were handed over late; "
        f"{1 - result.late_after_late_handover:.1%} were handed over on time.",
    ]
    if result.handover_before_delivery_broken:
        lines.append(
            f"{result.handover_before_delivery_broken} orders recorded as delivered before "
            "they were handed over are left out."
        )
    return "\n".join(lines)


@dataclass(frozen=True)
class Region:
    name: str
    orders: int
    late: int
    late_after_late_handover: int
    carrier_days: float  # median, valid rows only


def by_region(
    rows: Iterable[tuple[str, bool, bool, float]], min_orders: int = 500, label: str = "region"
) -> list[Region]:
    """The split per customer region, for regions with at least ``min_orders`` orders.

    Rows are (region, handed over late, delivered late, days from handover to delivery);
    rows with a negative carrier time are left out as in ``split``. Sorted by the share
    delivered late, highest first. If sellers caused the lateness, the share of late
    deliveries with a late handover would rise with it; if distance did, the carrier days
    would.
    """
    groups: dict[str, list[tuple[bool, bool, float]]] = {}
    for region, shipped_late, delivered_late, carrier_days in rows:
        if carrier_days < 0:
            continue
        groups.setdefault(region, []).append(
            (bool(shipped_late), bool(delivered_late), float(carrier_days))
        )
    regions = [
        Region(
            name,
            len(items),
            sum(late for _, late, _ in items),
            sum(shipped and late for shipped, late, _ in items),
            _median([days for _, _, days in items]),
        )
        for name, items in groups.items()
        if len(items) >= min_orders
    ]
    if not regions:
        raise LatenessError(f"no {label} has {min_orders} delivered orders")
    return sorted(regions, key=lambda r: (-r.late / r.orders, r.name))


def format_regions(regions: list[Region], label: str = "region") -> str:
    lines = [
        f"{label:<8}{'orders':>9}{'late':>8}{'late handover':>15}{'carrier days':>14}",
    ]
    for r in regions:
        share = r.late_after_late_handover / r.late if r.late else 0.0
        lines.append(
            f"{r.name:<8}{r.orders:>9,}{r.late / r.orders:>8.1%}{share:>15.1%}"
            f"{r.carrier_days:>13.1f}d"
        )
    lines.append(f"late handover: share of the {label}'s late deliveries handed over late")
    return "\n".join(lines)


def by_month(rows: Iterable[tuple[str, bool, bool, float]], min_orders: int = 500) -> list[Region]:
    """The same split per purchase month, in date order, for months with at least
    ``min_orders`` delivered orders. Rows are as in ``by_region`` with the month
    (``YYYY-MM``) in place of the region."""
    return sorted(by_region(rows, min_orders, "month"), key=lambda r: r.name)
