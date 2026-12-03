import numpy as np
import pandas as pd

from ml.train import QUARTILES, check_gates, cross_val_predict_grouped, evaluate, income_quartiles


def rows(n_tracts=8, n_dep=3):
    geoid = np.repeat([f"t{i}" for i in range(n_tracts)], n_dep)
    income = np.repeat(np.arange(n_tracts) * 1000.0, n_dep)
    return pd.DataFrame({"geoid": geoid, "median_income": income})


def test_income_quartiles_split_tracts_not_rows():
    df = rows()
    q = income_quartiles(df)
    per_tract = q.groupby(df["geoid"]).first()
    assert per_tract.value_counts().to_dict() == {label: 2 for label in QUARTILES}


def test_income_quartiles_leave_missing_income_unassigned():
    df = rows()
    df.loc[df["geoid"] == "t0", "median_income"] = np.nan
    assert income_quartiles(df)[df["geoid"] == "t0"].isna().all()


def test_grouped_cv_never_sees_test_tract():
    # Target = a tract-specific constant no feature explains: a model that saw
    # the tract in training would memorise it; out of fold it cannot.
    from sklearn.neighbors import KNeighborsRegressor

    df = rows(n_tracts=10, n_dep=5)
    df["x"] = np.repeat(np.arange(10), 5)
    y = pd.Series(np.repeat(np.arange(10) * 100.0, 5))
    pred = cross_val_predict_grouped(KNeighborsRegressor(n_neighbors=1), df[["x"]], y, df["geoid"])
    assert (pred != y).all()


def test_evaluate_and_gates():
    df = rows()
    q = income_quartiles(df)
    y = pd.Series(np.full(len(df), 100.0))
    pred = np.where(q == QUARTILES[0], 130.0, 110.0)  # worst MAE 30, others 10
    m = evaluate(y, pred, q, df["geoid"])
    assert m["mae_by_income_quartile"][QUARTILES[0]]["row_mae"] == 30
    assert m["quartile_mae_ratio"] == 3
    assert check_gates(m, max_mae=100, max_ratio=3) == []
    failures = check_gates(m, max_mae=10, max_ratio=2)
    assert len(failures) == 2 and "MAE" in failures[0] and "ratio" in failures[1]


def test_tract_level_mae_averages_out_departure_noise():
    # Errors of +50 and -50 at two departures cancel in the tract average.
    df = rows(n_tracts=4, n_dep=2)
    q = income_quartiles(df)
    y = pd.Series(np.full(len(df), 100.0))
    pred = np.tile([150.0, 50.0], 4)
    m = evaluate(y, pred, q, df["geoid"])
    assert m["mae"] == 50 and m["tract_mae"] == 0
    assert all(v["tract_mae"] == 0 for v in m["mae_by_income_quartile"].values())
