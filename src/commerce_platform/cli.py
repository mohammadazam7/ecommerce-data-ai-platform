"""Command-line entry point: ``commerce``."""

from __future__ import annotations

import argparse
import datetime as dt
import logging
from collections.abc import Sequence
from pathlib import Path

import pyarrow.parquet as pq

from commerce_platform import causal, cohorts, lateness, promises
from commerce_platform import stream as order_stream
from commerce_platform.lakehouse import QualityError, build_bronze, register
from commerce_platform.quality import ChecksError, format_outcomes, load_checks, run_checks
from commerce_platform.sources import ATTRIBUTION, FILES, fetch_all


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="commerce", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    d = sub.add_parser("download", help="download the pinned Olist source files")
    d.add_argument("--out", type=Path, default=Path("data/landing"), help="landing directory")
    d.add_argument(
        "--table",
        action="append",
        choices=[f.table for f in FILES],
        help="download only this table (repeatable); default is every table",
    )
    b = sub.add_parser("bronze", help="validate landed files and write the bronze layer")
    b.add_argument("--landing", type=Path, default=Path("data/landing"))
    b.add_argument("--lake", type=Path, default=Path("data/lake"))
    b.add_argument("--database", type=Path, default=Path("data/warehouse.duckdb"))
    c = sub.add_parser("check", help="run the data quality checks against the warehouse")
    c.add_argument("--database", type=Path, default=Path("data/warehouse.duckdb"))
    c.add_argument("--checks", type=Path, default=Path("quality/checks.toml"))
    e = sub.add_parser("causal", help="estimate what a late delivery costs in review stars")
    e.add_argument("--database", type=Path, default=Path("data/warehouse.duckdb"))
    e.add_argument("--resamples", type=int, default=200, help="bootstrap resamples")
    e.add_argument(
        "--seller-quality",
        action="store_true",
        help="also adjust for the seller's mean score on their other on-time orders",
    )
    h = sub.add_parser("cohorts", help="repeat purchase by month of first order")
    h.add_argument("--database", type=Path, default=Path("data/commerce.duckdb"))
    h.add_argument("--min-customers", type=int, default=100, help="smallest cohort to list")

    lt = sub.add_parser("lateness", help="late deliveries split by a late handover to the carrier")
    lt.add_argument("--database", type=Path, default=Path("data/commerce.duckdb"))
    lt.add_argument("--by-state", action="store_true", help="also split by the customer's state")
    lt.add_argument("--by-month", action="store_true", help="also split by the month of purchase")
    lt.add_argument(
        "--by-route",
        action="store_true",
        help="also split by seller state to customer state, for orders from one seller state",
    )
    lt.add_argument(
        "--min-orders",
        type=int,
        default=500,
        help="smallest group shown with --by-state, --by-month or --by-route",
    )

    m = sub.add_parser("promises", help="slack in the delivery promise, and a tighter rule")
    m.add_argument("--database", type=Path, default=Path("data/commerce.duckdb"))
    m.add_argument("--min-orders", type=int, default=500, help="smallest state to list")

    r = sub.add_parser("replay", help="replay orders from bronze as a stream of order events")
    r.add_argument("--lake", type=Path, default=Path("data/lake"))
    r.add_argument("--batches", type=int, default=1, help="windows to write this run")
    r.add_argument("--window-hours", type=float, default=24.0)
    r.add_argument(
        "--start",
        type=dt.datetime.fromisoformat,
        help="set the watermark first, to rerun or backfill from this time",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if args.command == "bronze":
        try:
            manifest = build_bronze(args.landing, args.lake)
        except QualityError as exc:
            for problem in exc.problems:
                print(problem)
            print(f"{len(exc.problems)} problem(s); bronze not written")
            return 1
        for name, meta in manifest["tables"].items():
            print(f"{name:<22} {meta['rows']:>9,} rows")
        register(args.lake, args.database)
        print(f"views registered in {args.database}")
        return 0
    if args.command == "check":
        try:
            outcomes = run_checks(args.database, load_checks(args.checks))
        except (ChecksError, OSError) as exc:
            print(f"commerce: {exc}")
            return 2
        print(format_outcomes(outcomes))
        return 0 if all(o.passed for o in outcomes) else 1
    if args.command == "lateness":
        import duckdb

        if not args.database.is_file():
            print(f"commerce: no warehouse at {args.database}")
            return 2
        connection = duckdb.connect(str(args.database), read_only=True)
        try:
            legs = connection.execute(lateness.LEGS_SQL).fetchall()
            by_state = connection.execute(lateness.STATE_SQL).fetchall() if args.by_state else []
            months = connection.execute(lateness.MONTH_SQL).fetchall() if args.by_month else []
            routes = connection.execute(lateness.ROUTE_SQL).fetchall() if args.by_route else []
            multi = (
                connection.execute(lateness.MULTI_SELLER_STATE_SQL).fetchone()
                if args.by_route
                else None
            )
            left_out = int(multi[0]) if multi else 0
        finally:
            connection.close()
        try:
            print(lateness.format_split(lateness.split(legs)))
            if args.by_state:
                print()
                print(lateness.format_regions(lateness.by_region(by_state, args.min_orders)))
            if args.by_month:
                print()
                print(lateness.format_regions(lateness.by_month(months, args.min_orders), "month"))
            if args.by_route:
                print()
                print(
                    lateness.format_regions(
                        lateness.by_region(routes, args.min_orders, "route"), "route"
                    )
                )
                print(
                    f"{left_out:,} delivered orders from sellers in more than one state "
                    "have no single route and are left out"
                )
        except lateness.LatenessError as err:
            print(f"commerce: {err}")
            return 2
        return 0
    if args.command == "promises":
        import duckdb

        if not args.database.is_file():
            print(f"commerce: no warehouse at {args.database}")
            return 2
        connection = duckdb.connect(str(args.database), read_only=True)
        try:
            fetched = connection.execute(promises.DELIVERIES_SQL).fetchall()
        finally:
            connection.close()
        try:
            found = promises.deliveries(fetched)
            tests = [promises.backtest(found, coverage) for coverage in (0.9, 0.95, 0.99)]
        except promises.PromiseError as err:
            print(f"commerce: {err}")
            return 2
        states = promises.by_state(found, min_orders=args.min_orders)
        print(promises.format_report(states, tests))
        print("\n" + promises.format_by_state(promises.backtest_by_state(found, 0.95), 0.95))
        print("\n" + promises.format_frontier(promises.frontier(found)))
        return 0
    if args.command == "cohorts":
        import duckdb

        if not args.database.is_file():
            print(f"commerce: no warehouse at {args.database}")
            return 2
        connection = duckdb.connect(str(args.database), read_only=True)
        try:
            orders = connection.execute(cohorts.ORDERS_SQL).fetchall()
        finally:
            connection.close()
        try:
            result = cohorts.retention(orders)
        except cohorts.CohortError as err:
            print(f"commerce: {err}")
            return 2
        print(cohorts.format_retention(result, min_customers=args.min_customers))
        return 0
    if args.command == "causal":
        import duckdb

        if not args.database.is_file():
            print(f"commerce: no warehouse at {args.database}")
            return 2
        connection = duckdb.connect(str(args.database), read_only=True)
        try:
            cursor = connection.execute(causal.LATE_DELIVERY_SQL)
            names = [d[0] for d in cursor.description]
            rows = cursor.fetchall()
        finally:
            connection.close()
        columns = {name: [row[i] for row in rows] for i, name in enumerate(names)}
        study = causal.late_delivery_study(columns, seller_quality=args.seller_quality)
        estimates = causal.estimate_all(study.design, resamples=args.resamples)
        weights = causal.att_weights(study.design.treated, causal.propensity(study.design))
        title = "Late delivery and review scores"
        if args.seller_quality:
            title += ", also adjusting for seller quality"
        print(
            causal.format_study(
                estimates, study, causal.balance(study.design, weights), title=title
            )
        )
        return 0
    if args.command == "replay":
        orders = pq.read_table(args.lake / "bronze" / "orders" / "orders.parquet")
        events = order_stream.order_events(orders)
        done = order_stream.replay(
            events,
            args.lake / "stream" / "order_events",
            window=dt.timedelta(hours=args.window_hours),
            batches=args.batches,
            start=args.start,
        )
        for b in done:
            print(f"{b.start:%Y-%m-%d %H:%M} to {b.end:%Y-%m-%d %H:%M}  {b.rows:>6,} events")
        print(f"watermark {done[-1].end if done else 'unchanged'}")
        return 0
    paths = fetch_all(args.out, args.table)
    for table, path in paths.items():
        print(f"{table:<22} {path}")
    print(ATTRIBUTION)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
