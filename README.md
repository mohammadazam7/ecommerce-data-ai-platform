# ecommerce-data-ai-platform

[![CI](https://github.com/mohammadazam7/ecommerce-data-ai-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/mohammadazam7/ecommerce-data-ai-platform/actions/workflows/ci.yml)

An end-to-end commerce data and machine learning platform on real marketplace data:
from raw order exports to tested data marts, customer analytics, production-style
models and controlled experiments.

> **Status:** in development. The project foundation is in place; see the
> [roadmap](docs/ROADMAP.md) for milestone dates. Results will be published here only
> once they have been measured.

## Overview

An online marketplace generates orders, payments, deliveries and reviews across
thousands of sellers. The questions that matter are cross-cutting: which customers are
worth retaining, how much a late delivery really costs in satisfaction, which orders are
likely to arrive late, how demand will move next month, and whether a change to the
checkout or delivery promise actually helped.

This project answers them on the public [Olist](https://github.com/olist/work-at-olist-data)
Brazilian marketplace data set: about 100,000 orders placed from 2016 to 2018, with
customers, sellers, products, payments, delivery dates and written reviews in
Portuguese. The data is real and anonymised, which keeps every result checkable.

## Architecture

```mermaid
flowchart LR
    O[Olist CSV exports] --> D[Download and<br/>schema contracts]
    D --> L[(Parquet lakehouse<br/>on DuckDB)]
    D --> E[Replayed order<br/>event stream]
    E --> L
    L --> T[dbt staging<br/>and marts]
    T --> A[Customer analytics:<br/>cohorts, RFM, CLV]
    T --> C[Causal study:<br/>late delivery vs reviews]
    T --> M[Models: late delivery,<br/>demand, sentiment]
    M --> R[MLflow tracking<br/>and registry]
    R --> S[FastAPI serving<br/>and drift monitoring]
    T --> X[Experimentation toolkit]
    T --> G[Commerce Globe<br/>3D web app]
```

| Layer | Responsibility |
|---|---|
| Ingestion | Download the exports, validate them against schema contracts, write a Parquet lakehouse, and replay orders as an event stream for incremental processing |
| Modelling | dbt marts for orders, customers, sellers, products, reviews and deliveries, with tests and contracts, orchestrated with data quality checks |
| Analytics | Cohort retention, RFM segmentation, customer lifetime value, and the effect of late deliveries on review scores |
| Machine learning | Late-delivery prediction, demand forecasting by category and review sentiment, each against a simple baseline, with model cards |
| Operations | Experiment tracking and a model registry, batch scoring, an HTTP service and drift monitoring |
| Experimentation | Power analysis, variance reduction (CUPED) and sequential testing on simulated experiments built from real baselines |

## Getting started

```bash
python -m venv .venv && source .venv/bin/activate
make install
make check

commerce download                 # nine Olist files, pinned and checksummed
commerce bronze                   # validate every table and write the bronze layer
commerce replay --batches 30      # replay the next 30 days of order events
```

`commerce bronze` refuses to write anything if a table breaks its contract. `commerce
replay` keeps a watermark in `data/lake/stream/order_events/`; run it again to continue,
or pass `--start` to rerun from an earlier time without duplicating events. See
[docs/DATA.md](docs/DATA.md) for the source, licence and table quirks.

## The marts

`dbt/` builds staging views over bronze and six marts in DuckDB:

- `marts.fct_orders`, one row per order: basket size, item and freight value, what was
  paid, delivery time and whether it arrived on a later calendar day than promised.
- `marts.dim_customers`, one row per person. Olist issues a new `customer_id` for every
  order, so a person is `customer_unique_id`; joining on `customer_id` would count every
  repeat buyer as a new customer.
- `marts.fct_order_items`, one row per item, with buyer, category in English and the
  seller's state joined in.
- `marts.fct_order_reviews`, one row per reviewed order. In the source an order can be
  reviewed more than once and one review can cover several orders, so the most recently
  answered review stands for the order and a count is kept.
- `marts.dim_products` and `marts.dim_sellers`, with what each sold. Items of canceled
  and unavailable orders are not sales. A seller's review score uses only orders where
  that seller was the only one, because a review belongs to an order, not to a seller.

```bash
cd dbt && dbt build --profiles-dir .
```

On the full data set (pinned commit; 13 models and 40 tests run in 3.2 seconds on 2 vCPUs
of an Intel Xeon at 2.80GHz): 99,441 orders from 96,096 people, of whom 2,997 ordered more
than once. 96,476 orders have a delivery date and 6,535 of those (6.8%) arrived after
the promised day. Payments match items plus freight to the cent for every order with
items except 450 (0.5%), and 775 orders have no items at all; a dbt test fails the build
if the mismatch passes 1%, which is what a join fanning out would look like.

The same run gives 112,650 items, 32,951 products (222 of them never sold, 610 without a
category) and 3,095 sellers. 98,673 orders have a review and 547 of those were reviewed
more than once. Reviewed orders that arrived on time average 4.29 stars and those that
arrived late 2.27. That is a description, not an effect: late orders differ from on-time
ones in other ways too (distance, category, season). Separating those is the
[causal study](#what-a-late-delivery-costs-in-review-stars) below.

## Data quality checks

dbt tests say the models are built correctly: keys are unique, references resolve. They
do not say the data is plausible. A load that silently dropped a third of the orders
passes every key test. `commerce check` runs a second kind of check, on the values: each
is a query that returns one number, with the range it must stay in, declared in
[quality/checks.toml](quality/checks.toml).

```text
pass  every bronze order reaches the order fact: 0 (expected 0)
pass  every bronze item reaches the item fact: 0 (expected 0)
pass  orders loaded: 99,441 (expected at least 90000)
pass  share of orders with no items: 0.00779357 (expected at most 0.02)
pass  share of delivered orders that arrived late: 0.0677371 (expected 0.02 to 0.2)
pass  share of orders with items whose payments do not match their value: 0.00456089 (expected at most 0.01)
pass  share of delivered orders with a review: 0.993304 (expected at least 0.95)
pass  mean review score: 4.08639 (expected 3.5 to 4.5)
pass  share of items whose product has no category: 0.0142299 (expected at most 0.03)
pass  sellers with sales but no state: 0 (expected at most 0)
pass  customers counted once: 0 (expected 0)
11 of 11 checks passed
```

That is the output on the full data set. A check whose query fails or returns no number
fails; it is never skipped, and the command exits with status 1 so a pipeline stops.
Checks run on a read-only connection. Adding one is a few lines of TOML and no code.

## Seller or carrier?

A delivery has two legs: the seller hands the order to the carrier by the items'
ship-by date, then the carrier takes it to the customer. `fct_orders` now carries
`handed_to_carrier_at`, `ship_by` (the latest among the order's items) and
`shipped_late`, and `commerce lateness` splits late deliveries by the handover:

```text
96,453 delivered orders with both dates; 6,534 arrived late

handover to carrier      orders    late  carrier days
on time                  87,755    5.4%          7.1d
after ship-by date        8,698   20.9%          7.2d

27.8% of late deliveries were handed over late; 72.2% were handed over on time.
22 orders recorded as delivered before they were handed over are left out.
```

- **A late handover makes a late delivery four times as likely** (20.9% against 5.4%),
  and the carrier leg takes the same week either way (7.2 days against 7.1), so a late
  handover is not made up in transit.
- **Most late deliveries were handed over on time.** 72% of them left the seller by the
  ship-by date, so the larger share of lateness arises after the handover, between the
  carrier and the promise. Sellers that ship late are worth chasing; they are not most
  of the problem.

This is a split, not a blame: either leg can be the cause in either group. 22 orders
are recorded as delivered before they were handed over and are left out.

`commerce lateness --by-state` splits the same orders by the customer's state (states
with at least 500 delivered orders):

| State | Orders | Late | Late deliveries handed over late | Median carrier days |
|---|---|---|---|---|
| MA | 720 | 17.4% | 22.4% | 15.4 |
| CE | 1,281 | 13.7% | 15.9% | 14.7 |
| BA | 3,254 | 12.2% | 15.7% | 13.8 |
| RJ | 12,353 | 12.1% | 21.9% | 8.3 |
| MG | 11,347 | 4.6% | 31.9% | 7.2 |
| SP | 40,486 | 4.5% | 41.0% | 4.4 |
| PR | 4,921 | 4.0% | 26.1% | 7.2 |

Seven of the 17 states shown; the command prints them all. Lateness follows distance:
the northeastern states with two-week carrier legs are late three to four times as often as Sao
Paulo, and there a late handover explains under a quarter of late deliveries. In Sao
Paulo, where the carrier leg is 4.4 days, the few late orders are more often the
seller's (41%). Rio de Janeiro is the exception: as late as Bahia with a carrier leg
half as long, so its lateness is not distance alone. This is one dataset with no
carrier names, so it cannot say which carrier or route.

`--by-month` splits by the month of purchase instead. Two peaks stand out from the
1% to 8% of most months:

| Month | Orders | Late | Late deliveries handed over late | Median carrier days |
|---|---|---|---|---|
| 2017-11 | 7,288 | 12.4% | 35.2% | 8.8 |
| 2018-02 | 6,556 | 14.1% | 19.7% | 11.0 |
| 2018-03 | 7,003 | 19.0% | 15.5% | 9.9 |

November 2017 is the busiest month in the data, and its late share rose with a normal
mix of seller and carrier causes. February and March 2018 are different: the carrier
leg grew by three to four days while late handovers explained a smaller share than
usual, so the delay was on the carrier side. The data does not say why.

`--by-route` splits orders from a single seller state by where they went, and says how
many orders it left out because their sellers were in more than one state. Some of the
17 routes with at least 1,000 orders:

| Route | Orders | Late | Late deliveries handed over late | Median carrier days |
|---|---|---|---|---|
| SP -> RJ | 8,128 | 14.2% | 20.7% | 9.1 |
| SP -> BA | 2,302 | 12.9% | 12.5% | 14.1 |
| SP -> RS | 3,579 | 6.6% | 19.3% | 10.8 |
| SP -> MG | 7,412 | 5.3% | 27.2% | 7.3 |
| SP -> SP | 30,640 | 4.7% | 41.0% | 3.5 |
| RJ -> SP | 1,301 | 7.9% | 20.4% | 7.0 |

This narrows down the Rio de Janeiro exception above. Orders from Sao Paulo to Rio are
late 14.2% of the time with a 9.1-day carrier leg, while orders to Rio Grande do Sul
take longer (10.8 days) and are late less than half as often. So the problem is that
route, not distance and not the sellers: four in five of its late deliveries were
handed over on time. A tight delivery promise on that route would explain it; the
data cannot tell that apart from a slow carrier there.

## How much slack is in the delivery promise?

The study below finds that customers judge a delivery against the date they were
promised. `commerce promises` measures the promise itself: what was promised, what it
took, and what one alternative rule would have done (states with 2,000 or more orders
shown):

```text
state   orders  promised   took  slack    late
SP      40,500       19d     7d    12d    4.5%
RJ      12,354       25d    12d    13d   12.1%
MG      11,352       24d    10d    14d    4.6%
RS       5,344       29d    13d    16d    6.1%
PR       4,921       25d    10d    15d    4.0%
SC       3,548       26d    13d    13d    8.2%
BA       3,254       30d    17d    13d   12.2%
DF       2,077       25d    11d    14d    5.6%
all     96,476       24d    10d    14d    6.8%

Rule fitted on orders before 2018-01-20, judged on the 47,872 orders after it:
promise                            median promise    late
as it was                                     23d    8.0%
90% of past orders to the state               19d    9.9%
95% of past orders to the state               23d    4.9%
99% of past orders to the state               35d    0.9%
```

- **The typical order is promised 24 days and takes 10.** Two weeks of slack, in every
  large state.
- **The slack is not where the lateness is.** Rio de Janeiro and Bahia get about the
  same slack as everyone else and are late 12% of the time, almost three times the rate of
  Sao Paulo. One margin for the whole country is too much for some states and too
  little for others.
- **The 95% rule is less late, but not for free.** Overall it shows the same median
  promise as the real one on later orders, 23 days, and 4.9% late in place of 8.0%.
  That overall median hides what the rule does state by state:

```text
The 95% rule by state, on orders after the cutoff (the 10 largest of 21 states):
state   orders  promised    late   rule    late  change
SP      21,439       17d    5.2%    21d    3.6%     +4d
RJ       5,797       27d   14.0%    36d    6.9%     +9d
MG       5,537       24d    6.6%    23d    6.8%     -1d
RS       2,515       28d    7.3%    33d    4.7%     +5d
PR       2,476       24d    5.0%    25d    4.2%     +1d
SC       1,688       25d    9.1%    31d    4.6%     +6d
BA       1,561       28d   14.9%    36d    5.6%     +8d
DF       1,109       23d    7.2%    25d    5.7%     +2d
ES         955       24d   14.2%    29d    7.4%     +5d
GO         933       25d    8.1%    30d    4.1%     +5d
The rule promises sooner than the real median in 1 of 21 states and later in 20.
```

  It promises later than the real median in 20 of 21 states: four days later in Sao
  Paulo, nine in Rio de Janeiro. The two overall medians match only because of how
  the states mix. So most of the fall in lateness is bought with longer promises, and
  an earlier version of this section, which read the overall line as "better at the
  same length", was wrong. What the table does show is narrower: the states that are late
  most often under the real promises (Rio de Janeiro 14.0%, Bahia 14.9%, Espirito Santo
  14.2%) are where the rule adds the most days (nine, eight and five) and roughly
  halves lateness, while in Minas Gerais it changes almost nothing.

- **At equal length there is almost nothing to gain.** Comparing on the mean days
  promised, which cannot hide a longer promise the way a median can:

```text
Lateness against the mean days promised, on the 47,872 orders after the cutoff:
promise                            mean promise    late
80.0% of past orders to the state         16.8d   17.2%
85.0% of past orders to the state         18.4d   13.8%
90.0% of past orders to the state         20.9d    9.9%
92.5% of past orders to the state         23.3d    7.3%
95.0% of past orders to the state         26.6d    4.9%
97.5% of past orders to the state         31.7d    2.6%
99.0% of past orders to the state         41.0d    0.9%
as it was                                 23.0d    8.0%
At the real mean promise of 23.0 days the rule would be late 7.7% of the time, against 8.0%.
```

  The 95% rule promises 26.6 days on average against the real 23.0, which is where its
  lower lateness comes from. Held to the real length, a per-state rule is late 7.7% of
  the time against 8.0%. So the marketplace's own promises are about as well placed as
  this simple rule can do, and lateness can be traded against promise length along the
  curve above but not reduced for free by it.

The rule is fitted on orders bought before 2018-01-20 and judged only on the 47,872
bought after, because a rule fitted and judged on the same orders hits its target by
construction. It is a backtest of a promise rule and not a forecast of sales: a shorter
promise might change who orders, and this data cannot say.

## Do customers come back?

`commerce cohorts` groups customers by the month of their first order and reports the
share who had ordered again within 30, 90, 180 and 365 days of it. Return is measured
in days from each customer's own first order, and a cohort gets a value only for the
horizons it has fully lived through; the empty cells are cohorts too young to say.

```text
96,096 customers, 2,997 ordered more than once (3.1%); data ends 2018-10-17

first order  customers   within 30d   within 90d  within 180d  within 365d
2016-10            321        0.93%        0.93%        0.93%        1.87%
2017-01            764        3.66%        3.93%        4.71%        6.28%
2017-02          1,752        1.43%        1.77%        2.45%        3.54%
2017-03          2,636        1.82%        2.54%        3.00%        4.29%
2017-04          2,352        1.53%        2.13%        2.85%        4.21%
2017-05          3,596        2.28%        2.98%        3.75%        5.06%
2017-06          3,139        2.07%        2.96%        3.79%        5.16%
2017-07          3,894        2.18%        2.70%        3.42%        4.57%
2017-08          4,184        2.08%        2.82%        3.75%        4.71%
2017-09          4,130        2.06%        2.93%        3.66%        4.60%
2017-10          4,470        1.72%        2.35%        2.80%             
2017-11          7,304        1.82%        2.38%        2.88%             
2017-12          5,487        1.24%        1.86%        2.50%             
2018-01          7,025        1.59%        2.26%        2.80%             
2018-02          6,451        2.39%        3.02%        3.70%             
2018-03          6,965        1.52%        2.07%        2.50%             
2018-04          6,711        1.10%        1.71%                          
2018-05          6,622        1.07%        1.68%                          
2018-06          5,940        0.77%        1.21%                          
2018-07          6,071        1.56%                                       
2018-08          6,271        0.78%                                       
(4 cohorts with fewer than 100 customers are not listed)

All cohorts old enough to be observed at each horizon:
  within 30 days: 1.59% (1,530 of 96,090 customers)
  within 90 days: 2.27% (1,903 of 83,748 customers)
  within 180 days: 3.11% (2,006 of 64,475 customers)
  within 365 days: 4.62% (1,238 of 26,773 customers)
```

- **Almost nobody comes back.** 3.1% of customers ever order twice, and 4.6% of those
  observed for a full year do so within it. This is a marketplace of one-time buyers
  in this data, so anything built on repeat behaviour (lifetime value from purchase
  frequency, RFM segments, churn models) would be describing about 3,000 people out
  of 96,000. That is why those are not built here.
- **A third of the returns happen in the first month**: 1.6% within 30 days against
  4.6% within a year.
- **Read the last cohorts with care.** The data nominally ends on 2018-10-17, but only
  20 orders fall after August 2018 (6,512 in August, 16 in September, 4 in October).
  The rule above therefore treats the August 2018 cohort as observed for 30 days when
  its window falls in months with almost no data, so its 0.78% is understated. The
  same applies in part to June at 90 days.

## What a late delivery costs in review stars

Reviewed orders that arrived late average about two stars lower than those that arrived
on time. `commerce causal` asks how much of that gap is the lateness itself, by comparing
late orders with on-time orders that look the same on everything recorded before
delivery: order value, freight, basket size, payment type, the number of days promised,
month of purchase, customer state, seller state and product category (80 columns after
encoding). It reports the effect on the orders that were late, three ways:

- **regression adjustment**: least squares of the score on lateness and every
  covariate, reading off the coefficient on lateness;
- **inverse probability weighting**: model the chance of arriving late, and reweight
  on-time orders so that they resemble the late ones;
- **doubly robust**: a model fitted on on-time orders predicts what each late order
  would have scored, and the weighting corrects that model's errors. It stays
  consistent if either model is right.

```text
Late delivery and review scores
95,830 reviewed, delivered orders; 6,382 arrived late; 80 covariates

Effect of a late delivery on the review score, for the orders that were late:
  naive difference               -2.02 stars  (-2.05 to -1.97)
  regression adjustment          -1.99 stars  (-2.03 to -1.94)
  inverse probability weighting  -2.01 stars  (-2.05 to -1.96)
  doubly robust                  -2.01 stars  (-2.05 to -1.96)

Balance after weighting: largest standardised difference 0.029 (before: 0.421, on month=2018-03)

Mean score by arrival against the promised date:
  8 or more days early     4.32  (70,934 orders)
  1 to 7 days early        4.20  (17,234 orders)
  on the promised day      4.03  (1,280 orders)
  1 to 2 days late         3.51  (1,356 orders)
  3 to 7 days late         2.23  (2,244 orders)
  8 or more days late      1.70  (2,782 orders)

Late orders by when the review was written:
  on time                              4.29  (89,448 orders)
  late, reviewed after it arrived      3.72  (1,908 orders)
  late, reviewed while still waiting   1.65  (4,474 orders)
```

Intervals are 95% percentile intervals from 200 bootstrap resamples of the orders, with
both models refitted on each resample. How to read it:

- **Adjustment barely moves the estimate.** Late orders do differ from on-time ones
  (March 2018 alone is a 0.42 standardised difference), and weighting removes those
  differences to within 0.03, yet the gap stays at two stars. What is recorded about an
  order does not explain it. Adding the seller's mean score on their other orders as a
  covariate (`--seller-quality`, 92,488 orders with such a history) gives -1.98 stars
  (-2.02 to -1.94).
- **The score falls with every extra day**, and an order that arrives a week early
  scores higher than one that arrives on the promised day.
- **Most of the two stars is people still waiting.** 4,474 of the 6,382 late orders
  were reviewed before the parcel arrived, and those average 1.65. Late orders reviewed
  after arrival average 3.72, about half a star below on-time orders. This last split
  is a description and not an estimate: when the review was written is decided after
  the delay, so it cannot be adjusted for like the other columns.

The estimate is causal only if nothing unrecorded drives both lateness and the score.
Damaged or wrong items, carrier problems and split shipments are not in the data and
could do both, so read -2.0 as an upper bound on what the lateness alone costs. "Late"
means later than the date the customer was promised, and promises in this data are
generous (74% of these orders arrived 8 or more days early), so the result says nothing
about a marketplace that promises tighter dates. One review per order is used, the
latest.

## Data and licence

Code is released under the MIT licence. The Olist data set is published by Olist under
the MIT licence; it is downloaded by a script and not redistributed in this repository.
