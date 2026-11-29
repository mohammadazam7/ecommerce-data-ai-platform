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
