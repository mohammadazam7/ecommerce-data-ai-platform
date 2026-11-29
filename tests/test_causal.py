import numpy as np
import pytest

from commerce_platform.causal import (
    CausalError,
    Design,
    att_weights,
    balance,
    doubly_robust,
    estimate_all,
    least_squares,
    logistic,
    naive,
    one_hot,
    propensity,
    regression_adjustment,
    weighting,
)

TRUE_EFFECT = -1.5


def confounded(n: int = 20_000, seed: int = 0, *, effect: float = TRUE_EFFECT) -> Design:
    """Orders where a remote region both makes lateness likelier and lowers the score.

    The true effect of lateness is ``effect``. Remoteness adds its own penalty, so the
    naive gap overstates the damage lateness does.
    """
    rng = np.random.default_rng(seed)
    remote = rng.random(n) < 0.3
    value = rng.normal(size=n)
    p_late = 1 / (1 + np.exp(-(-2.2 + 2.0 * remote + 0.3 * value)))
    late = rng.random(n) < p_late
    score = 4.3 + effect * late - 0.8 * remote + 0.2 * value + rng.normal(scale=0.8, size=n)
    return Design(score, late, np.column_stack([remote.astype(float), value]), ("remote", "value"))


def test_the_naive_gap_is_biased_and_the_adjusted_estimators_are_not() -> None:
    design = confounded()
    assert naive(design) < TRUE_EFFECT - 0.25  # blames lateness for what remoteness did
    for estimator in (regression_adjustment, weighting, doubly_robust):
        assert estimator(design) == pytest.approx(TRUE_EFFECT, abs=0.06), estimator.__name__


def test_no_effect_is_reported_as_no_effect() -> None:
    design = confounded(effect=0.0, seed=1)
    assert naive(design) < -0.25  # a gap appears although lateness does nothing
    for estimator in (regression_adjustment, weighting, doubly_robust):
        assert estimator(design) == pytest.approx(0.0, abs=0.06)


def test_weighting_balances_the_covariates() -> None:
    design = confounded()
    scores = propensity(design)
    rows = {b.name: b for b in balance(design, att_weights(design.treated, scores))}
    assert abs(rows["remote"].before) > 0.5  # badly unbalanced to start with
    assert all(abs(b.after) < 0.05 for b in rows.values())
    assert next(iter(rows)) == "remote"  # worst imbalance first


def test_the_doubly_robust_estimate_survives_one_wrong_model() -> None:
    rng = np.random.default_rng(2)
    n = 30_000
    x = rng.normal(size=n)
    late = rng.random(n) < 1 / (1 + np.exp(-(-1.0 + 1.2 * x)))
    # The score depends on x squared; a straight-line outcome model is wrong.
    score = 4.0 + TRUE_EFFECT * late - 0.6 * x**2 + rng.normal(scale=0.5, size=n)
    linear_only = Design(score, late, x[:, None], ("x",))
    assert regression_adjustment(linear_only) != pytest.approx(TRUE_EFFECT, abs=0.05)
    assert doubly_robust(linear_only) == pytest.approx(TRUE_EFFECT, abs=0.08)


def test_intervals_cover_the_truth_for_adjusted_estimators_only() -> None:
    estimates = {e.name: e for e in estimate_all(confounded(n=6000, seed=3), resamples=60)}
    assert list(estimates) == [
        "naive difference",
        "regression adjustment",
        "inverse probability weighting",
        "doubly robust",
    ]
    assert estimates["naive difference"].high < TRUE_EFFECT
    for name in ("regression adjustment", "inverse probability weighting", "doubly robust"):
        e = estimates[name]
        assert e.low < TRUE_EFFECT < e.high and e.low < e.value < e.high


def test_the_same_seed_gives_the_same_intervals() -> None:
    design = confounded(n=3000)
    assert estimate_all(design, resamples=20, seed=5) == estimate_all(design, resamples=20, seed=5)
    without = estimate_all(design, resamples=0)
    assert all(e.low == e.value == e.high for e in without)


def test_least_squares_and_logistic_recover_known_coefficients() -> None:
    rng = np.random.default_rng(4)
    x = rng.normal(size=(5000, 2))
    y = 1.0 + 2.0 * x[:, 0] - 3.0 * x[:, 1]
    assert least_squares(x, y) == pytest.approx([1.0, 2.0, -3.0], abs=1e-9)
    weights = rng.random(5000) + 0.1
    assert least_squares(x, y, weights) == pytest.approx([1.0, 2.0, -3.0], abs=1e-9)
    p = 1 / (1 + np.exp(-(0.5 + 1.5 * x[:, 0] - 1.0 * x[:, 1])))
    labels = (rng.random(5000) < p).astype(float)
    assert logistic(x, labels, ridge=0.0) == pytest.approx([0.5, 1.5, -1.0], abs=0.15)


def test_logistic_stays_finite_when_a_column_separates_the_classes() -> None:
    x = np.array([[0.0], [0.0], [1.0], [1.0]])
    beta = logistic(x, np.array([0.0, 0.0, 1.0, 1.0]))
    assert np.all(np.isfinite(beta)) and beta[1] > 0


def test_weights_leave_treated_rows_alone_and_cap_extreme_propensities() -> None:
    treated = np.array([True, False, False, False])
    weights = att_weights(treated, np.array([0.9, 0.5, 0.2, 0.9999]))
    assert weights[:3] == pytest.approx([1.0, 1.0, 0.25])
    assert weights[3] == pytest.approx(0.99 / 0.01)


def test_one_hot_drops_the_commonest_level_and_pools_rare_ones() -> None:
    values = ["SP"] * 6 + ["RJ"] * 3 + ["AC", "RR", None]
    matrix, names = one_hot(values, "state", min_count=2)
    assert names == ["state=RJ", "state=(other)"]  # SP is the reference
    assert matrix[:, 0].tolist() == [0] * 6 + [1] * 3 + [0] * 3
    assert matrix[:, 1].tolist() == [0] * 9 + [1] * 3  # AC, RR and the missing one
    _, all_names = one_hot(values, "state")
    assert len(all_names) == 4 and "state=(missing)" in all_names
    constant, none = one_hot(["a", "a"], "x")
    assert constant.shape == (2, 0) and none == []


def test_a_design_must_be_consistent_and_have_both_groups() -> None:
    y, x = np.zeros(4), np.zeros((4, 1))
    with pytest.raises(CausalError, match="same rows"):
        Design(y, np.array([True, False, True]), x, ("a",))
    with pytest.raises(CausalError, match="same rows"):
        Design(y, np.array([True, False, True, False]), x, ("a", "b"))
    with pytest.raises(CausalError, match="boolean"):
        Design(y, np.array([1, 0, 1, 0]), x, ("a",))
    with pytest.raises(CausalError, match="both treated and untreated"):
        Design(y, np.array([True] * 4), x, ("a",))


def _columns(n: int = 4000, seed: int = 0) -> dict[str, list[object]]:
    """Rows shaped like the result of LATE_DELIVERY_SQL, with a planted effect of -1.5."""
    rng = np.random.default_rng(seed)
    remote = rng.random(n) < 0.3
    late = rng.random(n) < np.where(remote, 0.35, 0.08)
    score = np.clip(np.round(4.4 - 1.5 * late - 0.6 * remote + rng.normal(scale=0.7, size=n)), 1, 5)
    days = np.where(late, rng.integers(1, 15, size=n), -rng.integers(0, 12, size=n))
    return {
        "score": score.tolist(),
        "delivered_late": late.tolist(),
        "days_after_promise": days.tolist(),
        "answered_before_arrival": (late & (rng.random(n) < 0.7)).tolist(),
        "order_value": rng.gamma(2, 60, size=n).tolist(),
        "freight_value": rng.gamma(2, 10, size=n).tolist(),
        "items": rng.integers(1, 4, size=n).tolist(),
        "sellers": rng.integers(1, 3, size=n).tolist(),
        "main_payment_type": [("credit_card", "boleto")[i % 2] for i in range(n)],
        "promised_days": rng.integers(10, 40, size=n).tolist(),
        "purchase_month": [f"2018-{1 + i % 6:02d}" for i in range(n)],
        "customer_state": ["AM" if r else "SP" for r in remote],
        "category": [("toys", "books", None)[i % 3] for i in range(n)],
        "seller_state": ["SP"] * n,
        "seller_quality": [None if i % 10 == 0 else 4.0 + (i % 5) / 10 for i in range(n)],
    }


def test_the_study_design_has_named_covariates_and_recovers_the_planted_effect() -> None:
    from commerce_platform.causal import doubly_robust, late_delivery_study

    study = late_delivery_study(_columns())
    design = study.design
    assert study.rows == 4000 and design.covariates.shape == (4000, len(design.names))
    assert design.names[:6] == (
        "log order value",
        "log freight",
        "items",
        "several sellers",
        "promised days",
        "seller in customer's state",
    )
    assert "state=AM" in design.names and "category=(missing)" in design.names
    assert "seller quality" not in design.names
    assert naive(design) < -1.6  # remoteness inflates the gap
    assert doubly_robust(design) == pytest.approx(-1.5, abs=0.12)


def test_seller_quality_is_added_only_for_orders_that_have_it() -> None:
    from commerce_platform.causal import late_delivery_study

    study = late_delivery_study(_columns(), seller_quality=True)
    assert study.rows == 3600  # a tenth of the rows have no seller history
    assert "seller quality" in study.design.names
    assert len(study.days_after_promise) == len(study.answered_before_arrival) == 3600


def test_dose_response_and_review_timing_split_the_orders_completely() -> None:
    from commerce_platform.causal import dose_response, late_delivery_study, review_timing

    study = late_delivery_study(_columns())
    dose = dose_response(study)
    assert [r.label for r in dose] == [
        "8 or more days early",
        "1 to 7 days early",
        "on the promised day",
        "1 to 2 days late",
        "3 to 7 days late",
        "8 or more days late",
    ]
    assert sum(r.orders for r in dose) == 4000
    timing = review_timing(study)
    assert [r.label for r in timing] == [
        "on time",
        "late, reviewed after it arrived",
        "late, reviewed while still waiting",
    ]
    assert sum(r.orders for r in timing) == 4000
    assert timing[0].orders == int((~study.design.treated).sum())
    assert timing[0].mean_score > timing[1].mean_score


def test_the_report_states_the_estimates_the_balance_and_both_splits() -> None:
    from commerce_platform.causal import format_study, late_delivery_study

    study = late_delivery_study(_columns())
    estimates = estimate_all(study.design, resamples=10)
    weights = att_weights(study.design.treated, propensity(study.design))
    text = format_study(estimates, study, balance(study.design, weights), title="Study")
    lines = text.splitlines()
    assert lines[0] == "Study"
    assert lines[1].startswith("4,000 reviewed, delivered orders; ")
    assert sum("stars  (" in line for line in lines) == 4
    assert any(
        line.startswith("Balance after weighting: largest standardised difference")
        for line in lines
    )
    assert "  on the promised day" in text and "late, reviewed while still waiting" in text


def test_the_command_runs_the_study_against_a_warehouse(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    import duckdb

    from commerce_platform.cli import main

    columns = _columns(1500, seed=1)
    path = tmp_path / "wh.duckdb"
    connection = duckdb.connect(str(path))
    connection.execute("create schema marts")
    connection.execute(
        "create table marts.fct_orders (order_id varchar, customer_unique_id varchar, "
        "purchased_at timestamp, estimated_delivery_at timestamp, delivered_at timestamp, "
        "order_value double, freight_value double, items bigint, sellers bigint, "
        "main_payment_type varchar, delivered_late boolean)"
    )
    connection.execute(
        "create table marts.fct_order_reviews (order_id varchar, score integer, "
        "days_after_promise bigint, answered_at timestamp)"
    )
    connection.execute(
        "create table marts.dim_customers (customer_unique_id varchar, state varchar)"
    )
    connection.execute(
        "create table marts.fct_order_items (order_id varchar, category_english varchar, "
        "price double, seller_id varchar, seller_state varchar)"
    )
    for i in range(1500):
        late, days = columns["delivered_late"][i], int(columns["days_after_promise"][i])  # type: ignore[call-overload]
        connection.execute(
            "insert into marts.fct_orders values (?, ?, timestamp '2018-03-01', "
            "timestamp '2018-03-21', timestamp '2018-03-21' + to_days(?), ?, ?, 1, 1, 'boleto', ?)",
            [f"o{i}", f"u{i}", days, columns["order_value"][i], columns["freight_value"][i], late],
        )
        answered = "2018-03-22" if columns["answered_before_arrival"][i] else "2018-06-01"
        connection.execute(
            "insert into marts.fct_order_reviews values (?, ?, ?, ?)",
            [f"o{i}", int(columns["score"][i]), days, answered],  # type: ignore[call-overload]
        )
        connection.execute(
            "insert into marts.dim_customers values (?, ?)", [f"u{i}", columns["customer_state"][i]]
        )
        connection.execute(
            "insert into marts.fct_order_items values (?, 'toys', 10.0, ?, 'SP')",
            [f"o{i}", f"s{i % 20}"],
        )
    connection.close()

    assert main(["causal", "--database", str(path), "--resamples", "5"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Late delivery and review scores\n1,500 reviewed, delivered orders; ")
    assert "doubly robust" in out and "Late orders by when the review was written:" in out
    assert main(["causal", "--database", str(path), "--resamples", "5", "--seller-quality"]) == 0
    assert "also adjusting for seller quality" in capsys.readouterr().out
    assert main(["causal", "--database", str(tmp_path / "none.duckdb")]) == 2
    assert "no warehouse" in capsys.readouterr().out
