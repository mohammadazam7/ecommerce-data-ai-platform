# Changelog

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added
- `commerce lateness --by-route` says how many delivered orders it left out because their
  sellers were in more than one state.
- `commerce lateness --by-route`: the seller or carrier split per seller state to customer
  state, for orders from one seller state.
- `commerce lateness --by-month`: the seller or carrier split per purchase month.
- `commerce lateness --by-state`: the seller or carrier split per customer state.
- `fct_orders` gains `handed_to_carrier_at`, `ship_by` and `shipped_late`, and
  `commerce lateness` splits late deliveries by a late handover to the carrier.
- `commerce promises` compares the per-state rule with the real promises at equal mean
  length: 7.7% late against 8.0%.
- `commerce promises` breaks the 95% rule down by state.

### Fixed
- `commerce lateness --by-month` and `--by-route` say "no month" or "no route" when no
  group is big enough, instead of "no region".
- README: the per-state promise rule is later than the real promise in 20 of 21
  states. The earlier reading of the overall figures as "better at the same length"
  was wrong and is corrected.
- `commerce promises`: days promised against days taken by state, and a per-state
  promise rule fitted on earlier orders and judged on later ones.
- `commerce cohorts`: repeat purchase within 30, 90, 180 and 365 days by month of first
  order, with cohorts too young for a horizon left empty.
- `commerce causal`: the effect of a late delivery on the review score, by regression
  adjustment, inverse probability weighting and a doubly robust estimator, with a
  balance check, bootstrap intervals, the score by days early or late, and late orders
  split by whether the review was written before the parcel arrived.
- `commerce check`: data quality checks on the marts, declared in `quality/checks.toml`
  as a query that returns one number and the range it must stay in.
- Four more marts: `fct_order_items`, `fct_order_reviews` (one row per reviewed order),
  `dim_products` and `dim_sellers`, with staging models for sellers, products and
  reviews, relationship tests between the marts and a check that item totals match
  order totals.
- dbt project over bronze: staging views, `marts.fct_orders` (one row per order with
  basket, payment and delivery against the promised day) and `marts.dim_customers`
  (one row per `customer_unique_id`), with a contract, data tests and a payment
  reconciliation check.

## [0.1.0] - 2026-11-05

### Added
- `commerce download`: the nine Olist source files pinned to one commit and checked
  against SHA-256 digests.
- Schema contracts for every source table (types, nullability, keys, allowed codes,
  foreign keys).
- `commerce bronze`: a validated Parquet bronze layer with a manifest, registered as
  DuckDB views.
- `commerce replay`: orders replayed as an incremental stream of order events with a
  watermark and idempotent reruns.
- docs/DATA.md: source, licence, layers and table quirks.
- Project foundation: package layout, CI (ruff, mypy in strict mode, pytest on Python
  3.11 to 3.13, coverage gate, dependency audit), pinned dependencies, roadmap,
  contributor guide, security policy, issue and pull request templates.

[Unreleased]: https://github.com/mohammadazam7/ecommerce-data-ai-platform/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/mohammadazam7/ecommerce-data-ai-platform/releases/tag/v0.1.0
