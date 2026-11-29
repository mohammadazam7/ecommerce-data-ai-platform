"""How much does a late delivery cost in review stars? Estimated, with the assumptions.

Late orders are reviewed about two stars lower than on-time ones. That gap is not the
effect of lateness, because late orders differ from on-time orders in other ways that
also move reviews: they go to remoter states, cluster in congested months, and are more
often split between sellers. This module estimates the effect of lateness itself, on the
orders that were late (the average effect on the treated), four ways:

- **Naive difference**: late mean minus on-time mean. The number to distrust.
- **Regression adjustment**: least squares of the score on lateness and the covariates.
- **Inverse probability weighting**: a logistic model gives each order's probability of
  being late given its covariates; on-time orders are reweighted to look like the late
  ones. Balance tables show whether the reweighting worked.
- **Doubly robust**: an outcome model fitted on on-time orders predicts what each late
  order would have scored on time, and the weighting corrects that model's errors. It
  is right if either the outcome model or the propensity model is.

All of them rest on one assumption that the data cannot check: that the covariates
include everything that drives both lateness and reviews. ``late_delivery_study`` can
add one plausible omitted cause, the seller's usual quality, to show how far the
estimate moves.

Only the standard library and numpy are used, so every step can be read here.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np


class CausalError(ValueError):
    pass


@dataclass(frozen=True)
class Design:
    """The outcome, the treatment and a covariate matrix with named columns."""

    outcome: np.ndarray  # (n,)
    treated: np.ndarray  # (n,) of bool
    covariates: np.ndarray  # (n, p), no intercept column
    names: tuple[str, ...]

    def __post_init__(self) -> None:
        n = len(self.outcome)
        if self.treated.shape != (n,) or self.covariates.shape != (n, len(self.names)):
            raise CausalError("outcome, treatment and covariates must describe the same rows")
        if self.treated.dtype != bool:
            raise CausalError("treated must be a boolean array")
        if not self.treated.any() or self.treated.all():
            raise CausalError("both treated and untreated rows are needed")


def one_hot(
    values: Sequence[object], prefix: str, *, min_count: int = 1
) -> tuple[np.ndarray, list[str]]:
    """Indicator columns for the levels of ``values``, leaving the most common level out
    as the reference. Levels with fewer than ``min_count`` rows share one "other" column,
    so a level with three orders does not get a coefficient of its own."""
    labels = np.array(["(missing)" if v is None else str(v) for v in values], dtype=object)
    levels, counts = np.unique(labels, return_counts=True)
    order = np.argsort(-counts, kind="stable")
    kept = [str(levels[i]) for i in order if counts[i] >= min_count]
    rare = [str(levels[i]) for i in order if counts[i] < min_count]
    if not kept:
        kept, rare = [str(levels[order[0]])], [str(levels[i]) for i in order[1:]]
    columns, names = [], []
    for level in kept[1:]:  # the first, most common level is the reference
        columns.append(labels == level)
        names.append(f"{prefix}={level}")
    if rare:
        columns.append(np.isin(labels, rare))
        names.append(f"{prefix}=(other)")
    if not columns:
        return np.zeros((len(labels), 0)), []
    return np.column_stack(columns).astype(float), names


def _with_intercept(x: np.ndarray) -> np.ndarray:
    return np.column_stack([np.ones(len(x)), x])


def _standardise(x: np.ndarray) -> np.ndarray:
    """Columns on a common scale, so one ridge penalty treats them alike."""
    scale = x.std(axis=0)
    return (x - x.mean(axis=0)) / np.where(scale > 0, scale, 1.0)


def least_squares(x: np.ndarray, y: np.ndarray, weights: np.ndarray | None = None) -> np.ndarray:
    """Coefficients of a weighted least-squares fit with an intercept first."""
    design = _with_intercept(x)
    if weights is not None:
        root = np.sqrt(weights)[:, None]
        design, y = design * root, y * root[:, 0]
    coefficients, *_ = np.linalg.lstsq(design, y, rcond=None)
    return np.asarray(coefficients)


def logistic(
    x: np.ndarray, y: np.ndarray, *, ridge: float = 1e-3, iterations: int = 50
) -> np.ndarray:
    """Logistic regression by Newton's method, intercept first.

    The small ridge penalty (not on the intercept) keeps the fit finite when an indicator
    column happens to separate the classes.
    """
    design = _with_intercept(x)
    beta = np.zeros(design.shape[1])
    penalty = np.full(design.shape[1], ridge * len(y))
    penalty[0] = 0.0
    for _ in range(iterations):
        p = 1.0 / (1.0 + np.exp(-np.clip(design @ beta, -30, 30)))
        gradient = design.T @ (p - y) + penalty * beta
        hessian = (design * (p * (1 - p))[:, None]).T @ design + np.diag(penalty)
        step = np.linalg.solve(hessian, gradient)
        beta = beta - step
        if np.max(np.abs(step)) < 1e-8:
            break
    return beta


def propensity(design: Design) -> np.ndarray:
    """Each row's estimated probability of being treated, given its covariates."""
    x = _standardise(design.covariates)
    beta = logistic(x, design.treated.astype(float))
    return np.asarray(1.0 / (1.0 + np.exp(-np.clip(_with_intercept(x) @ beta, -30, 30))))


def att_weights(treated: np.ndarray, scores: np.ndarray, *, clip: float = 0.99) -> np.ndarray:
    """Weights that make the untreated rows resemble the treated ones: 1 for a treated
    row and p / (1 - p) for an untreated one. Propensities above ``clip`` are capped so
    a handful of near-certain rows cannot carry the whole comparison."""
    capped = np.minimum(scores, clip)
    return np.where(treated, 1.0, capped / (1.0 - capped))


@dataclass(frozen=True)
class Balance:
    name: str
    before: float  # standardised mean difference, treated minus untreated
    after: float  # the same after weighting the untreated rows


def balance(design: Design, weights: np.ndarray) -> list[Balance]:
    """Standardised mean differences per covariate, before and after weighting, largest
    imbalance first. Below 0.1 in absolute value is the usual bar for "balanced"."""
    t, c = design.treated, ~design.treated
    rows = []
    for j, name in enumerate(design.names):
        column = design.covariates[:, j]
        spread = np.sqrt((column[t].var() + column[c].var()) / 2)
        if spread == 0:
            continue
        treated_mean = column[t].mean()
        before = (treated_mean - column[c].mean()) / spread
        after = (treated_mean - np.average(column[c], weights=weights[c])) / spread
        rows.append(Balance(name, float(before), float(after)))
    return sorted(rows, key=lambda b: -abs(b.before))


def naive(design: Design) -> float:
    return float(design.outcome[design.treated].mean() - design.outcome[~design.treated].mean())


def regression_adjustment(design: Design) -> float:
    """The coefficient on treatment in a least-squares fit with every covariate."""
    x = np.column_stack([design.treated.astype(float), design.covariates])
    return float(least_squares(x, design.outcome)[1])


def weighting(design: Design, scores: np.ndarray | None = None) -> float:
    """Treated mean minus the reweighted untreated mean."""
    scores = propensity(design) if scores is None else scores
    weights = att_weights(design.treated, scores)
    t, c = design.treated, ~design.treated
    return float(design.outcome[t].mean() - np.average(design.outcome[c], weights=weights[c]))


def doubly_robust(design: Design, scores: np.ndarray | None = None) -> float:
    """Outcome model fitted on the untreated rows, corrected by weighting its errors."""
    scores = propensity(design) if scores is None else scores
    weights = att_weights(design.treated, scores)
    t, c = design.treated, ~design.treated
    beta = least_squares(design.covariates[c], design.outcome[c])
    predicted = _with_intercept(design.covariates) @ beta
    residual = design.outcome - predicted
    return float(residual[t].mean() - np.average(residual[c], weights=weights[c]))


ESTIMATORS = (
    "naive difference",
    "regression adjustment",
    "inverse probability weighting",
    "doubly robust",
)


def _all(design: Design) -> dict[str, float]:
    scores = propensity(design)  # fitted once and shared by the two that need it
    return {
        "naive difference": naive(design),
        "regression adjustment": regression_adjustment(design),
        "inverse probability weighting": weighting(design, scores),
        "doubly robust": doubly_robust(design, scores),
    }


@dataclass(frozen=True)
class Estimate:
    name: str
    value: float
    low: float  # 95% bootstrap interval
    high: float


def estimate_all(design: Design, *, resamples: int = 200, seed: int = 0) -> list[Estimate]:
    """Every estimator with a percentile bootstrap interval. Each resample redraws rows
    and refits everything, the propensity model included, so the interval reflects the
    uncertainty of the whole procedure."""
    rng = np.random.default_rng(seed)
    n = len(design.outcome)
    draws: dict[str, list[float]] = {name: [] for name in ESTIMATORS}
    for _ in range(resamples):
        rows = rng.integers(0, n, size=n)
        sample = Design(
            design.outcome[rows], design.treated[rows], design.covariates[rows], design.names
        )
        for name, value in _all(sample).items():
            draws[name].append(value)
    out = []
    for name, value in _all(design).items():
        low, high = np.percentile(draws[name], [2.5, 97.5]) if resamples else (value, value)
        out.append(Estimate(name, value, float(low), float(high)))
    return out


# One row per delivered, reviewed order with items. Everything selected as a covariate
# is fixed before the parcel is late or on time; how long delivery took is left out on
# purpose, because it is how lateness happens, not something to hold constant.
LATE_DELIVERY_SQL = """
with main_item as (
    select
        order_id,
        arg_max(category_english, price) as category,
        arg_max(seller_id, price) as seller_id,
        arg_max(seller_state, price) as seller_state
    from marts.fct_order_items
    group by order_id
),

orders as (
    select
        r.order_id,
        r.score,
        o.delivered_late,
        r.days_after_promise,
        r.answered_at < o.delivered_at as answered_before_arrival,
        o.order_value,
        o.freight_value,
        o.items,
        o.sellers,
        o.main_payment_type,
        date_diff('day', cast(o.purchased_at as date), cast(o.estimated_delivery_at as date))
            as promised_days,
        strftime(o.purchased_at, '%Y-%m') as purchase_month,
        c.state as customer_state,
        m.category,
        m.seller_id,
        m.seller_state
    from marts.fct_order_reviews as r
    inner join marts.fct_orders as o using (order_id)
    inner join marts.dim_customers as c on c.customer_unique_id = o.customer_unique_id
    inner join main_item as m using (order_id)
    where o.delivered_late is not null
),

seller as (
    select
        seller_id,
        sum(score) filter (where not delivered_late) as on_time_score,
        count(*) filter (where not delivered_late) as on_time_orders
    from orders
    group by seller_id
)

select
    o.* exclude (seller_id),
    -- The seller's mean score on their other on-time orders: a stand-in for how good
    -- their products and service are apart from delivery. This order is excluded.
    case
        when s.on_time_orders - (not o.delivered_late)::int >= 5
            then (s.on_time_score - (case when o.delivered_late then 0 else o.score end))
                / (s.on_time_orders - (not o.delivered_late)::int)
    end as seller_quality
from orders as o
inner join seller as s using (seller_id)
order by o.order_id
"""


@dataclass(frozen=True)
class Study:
    design: Design
    days_after_promise: np.ndarray  # negative for early, 0 for on the promised day
    answered_before_arrival: np.ndarray  # the review was written while still waiting
    rows: int


def late_delivery_study(columns: dict[str, list[object]], *, seller_quality: bool = False) -> Study:
    """Build the design from the rows of ``LATE_DELIVERY_SQL`` given as columns.

    With ``seller_quality`` the seller's mean score on their other on-time orders is
    added as a covariate, restricted to orders whose seller has at least five of them.
    """

    def number(name: str) -> np.ndarray:
        return np.array(columns[name], dtype=float)

    keep = np.ones(len(columns["score"]), dtype=bool)
    if seller_quality:
        keep = np.array([v is not None for v in columns["seller_quality"]])
    same_state = np.array(
        [a == b for a, b in zip(columns["customer_state"], columns["seller_state"], strict=True)]
    )
    numeric = {
        "log order value": np.log1p(number("order_value")),
        "log freight": np.log1p(number("freight_value")),
        "items": number("items"),
        "several sellers": (number("sellers") > 1).astype(float),
        "promised days": number("promised_days"),
        "seller in customer's state": same_state.astype(float),
    }
    if seller_quality:
        quality = np.array(
            [0.0 if v is None else v for v in columns["seller_quality"]], dtype=float
        )
        numeric["seller quality"] = quality
    blocks = [np.column_stack(list(numeric.values()))]
    names = list(numeric)
    for column, prefix, min_count in (
        ("customer_state", "state", 200),
        ("purchase_month", "month", 200),
        ("category", "category", 500),
        ("main_payment_type", "payment", 200),
    ):
        matrix, level_names = one_hot(columns[column], prefix, min_count=min_count)
        blocks.append(matrix)
        names += level_names
    design = Design(
        outcome=number("score")[keep],
        treated=np.array(columns["delivered_late"], dtype=bool)[keep],
        covariates=np.column_stack(blocks)[keep],
        names=tuple(names),
    )
    waiting = np.array([bool(v) for v in columns["answered_before_arrival"]])
    return Study(design, number("days_after_promise")[keep], waiting[keep], int(keep.sum()))


@dataclass(frozen=True)
class DoseRow:
    label: str
    orders: int
    mean_score: float


def dose_response(study: Study) -> list[DoseRow]:
    """Mean score by how many days after the promised date the order arrived. If
    lateness itself lowers scores, the score should fall as the delay grows, not just
    differ between late and on time."""
    days, score = study.days_after_promise, study.design.outcome
    bands = (
        ("8 or more days early", days <= -8),
        ("1 to 7 days early", (days >= -7) & (days <= -1)),
        ("on the promised day", days == 0),
        ("1 to 2 days late", (days >= 1) & (days <= 2)),
        ("3 to 7 days late", (days >= 3) & (days <= 7)),
        ("8 or more days late", days >= 8),
    )
    return [
        DoseRow(label, int(mask.sum()), float(score[mask].mean()))
        for label, mask in bands
        if mask.any()
    ]


def review_timing(study: Study) -> list[DoseRow]:
    """Late orders split by whether the review was written before or after the parcel
    arrived, next to on-time orders.

    The marketplace asks for a review when an order is delivered or when its promised
    date passes, whichever is first. So many reviews of late orders were written by a
    customer who was still waiting, and they measure that, not the product. This split
    is a description: when a customer answers is itself affected by lateness, so the
    two late groups are not comparable to each other the way a covariate-adjusted
    estimate is.
    """
    late, waiting, score = study.design.treated, study.answered_before_arrival, study.design.outcome
    groups = (
        ("on time", ~late),
        ("late, reviewed after it arrived", late & ~waiting),
        ("late, reviewed while still waiting", late & waiting),
    )
    return [
        DoseRow(label, int(mask.sum()), float(score[mask].mean()))
        for label, mask in groups
        if mask.any()
    ]


def format_study(
    estimates: Sequence[Estimate],
    study: Study,
    balance_rows: Sequence[Balance],
    *,
    title: str,
) -> str:
    design = study.design
    worst = max(abs(b.after) for b in balance_rows)
    lines = [
        title,
        f"{study.rows:,} reviewed, delivered orders; {int(design.treated.sum()):,} arrived late; "
        f"{len(design.names)} covariates",
        "",
        "Effect of a late delivery on the review score, for the orders that were late:",
    ]
    lines += [
        f"  {e.name:<30} {e.value:+.2f} stars  ({e.low:+.2f} to {e.high:+.2f})" for e in estimates
    ]
    lines += [
        "",
        f"Balance after weighting: largest standardised difference {worst:.3f} "
        f"(before: {abs(balance_rows[0].before):.3f}, on {balance_rows[0].name})",
        "",
        "Mean score by arrival against the promised date:",
    ]
    lines += [
        f"  {r.label:<24} {r.mean_score:.2f}  ({r.orders:,} orders)" for r in dose_response(study)
    ]
    lines += ["", "Late orders by when the review was written:"]
    lines += [
        f"  {r.label:<36} {r.mean_score:.2f}  ({r.orders:,} orders)" for r in review_timing(study)
    ]
    return "\n".join(lines)
