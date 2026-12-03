"""Train and check the transit access model.

Fits a linear-regression baseline and a HistGradientBoostingRegressor to
predict jobs reachable within 45 minutes (jobs_45) from the features in
ml/data/dataset.parquet. Both are scored by 5-fold cross-validation grouped
by tract: every tract appears once per departure time, so a row-wise split
would put the same tract in training and test and inflate the score.

Gates (exit status 1 if any fails, so CI stops before deploying):
- the boosted model's cross-validated MAE is at most --max-mae;
- fairness: averaged over the departure window, the worst income quartile's
  tract-level MAE is at most --max-quartile-ratio times the best quartile's.

Fairness is judged on tract averages, not single departures, because
per-departure error is dominated by bus frequency: in lower-income tracts,
with less frequent service, access swings more with the minute you leave, so
even a perfect per-tract predictor has a 2.1x worse row-level MAE there.
Averaging over 7-9 AM removes that noise and leaves the model's systematic
error by neighborhood. Row-level MAE by quartile is still reported.

The boosted model is then refit on every row and saved with its metadata:

    python ml/train.py            # writes ml/artifacts/model.joblib, model_meta.json

model_meta.json holds the version (git SHA), data hash, metrics, MAE by
income quartile and the feature list; the API serves it at GET /model.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LinearRegression
from sklearn.metrics import mean_absolute_error, r2_score
from sklearn.model_selection import GroupKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ml.build_dataset import sha256  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "ml" / "data"
ARTIFACTS = ROOT / "ml" / "artifacts"

LABEL = "jobs_45"
QUARTILES = ["Q1 (lowest income)", "Q2", "Q3", "Q4 (highest income)"]  # as in analysis/equity.py

# Gates, set from the first real run (see ml/MODEL_CARD.md): MAE 83k, tract-level
# quartile ratio 1.59. The ratio gate blocks regressions; the goal is 1.5.
MAX_MAE = 92_000
MAX_QUARTILE_RATIO = 1.75


def make_models(seed: int = 0) -> dict:
    return {
        "linear": make_pipeline(SimpleImputer(strategy="median", add_indicator=True),
                                StandardScaler(), LinearRegression()),
        # Missing income stays NaN: the trees route it on their own.
        "hist_gradient_boosting": HistGradientBoostingRegressor(
            max_iter=500, learning_rate=0.05, random_state=seed),
    }


def income_quartiles(df: pd.DataFrame) -> pd.Series:
    """Quartile of median household income for each row, with equal numbers
    of tracts (not rows) per quartile, exactly like analysis/equity.py.
    Tracts without an income estimate get NaN."""
    tracts = df.drop_duplicates("geoid").set_index("geoid")["median_income"].dropna()
    q = pd.qcut(tracts, 4, labels=QUARTILES)
    return df["geoid"].map(q)


def cross_val_predict_grouped(model, X: pd.DataFrame, y: pd.Series, groups: pd.Series,
                              n_splits: int = 5) -> np.ndarray:
    """Out-of-fold predictions; no tract is in both a fold's training and test rows."""
    pred = np.empty(len(y), dtype=float)
    for train_idx, test_idx in GroupKFold(n_splits=n_splits).split(X, y, groups):
        fitted = sklearn.base.clone(model).fit(X.iloc[train_idx], y.iloc[train_idx])
        pred[test_idx] = fitted.predict(X.iloc[test_idx])
    return pred


def evaluate(y: pd.Series, pred: np.ndarray, quartile: pd.Series, groups: pd.Series) -> dict:
    """Overall MAE and R² by row; MAE by income quartile both by row and by
    tract (each tract's prediction and label averaged over its departures)."""
    rows = pd.DataFrame({"tract": groups.to_numpy(), "y": y.to_numpy(), "pred": pred,
                         "quartile": quartile.to_numpy()})
    tracts = rows.groupby("tract").agg(y=("y", "mean"), pred=("pred", "mean"),
                                       quartile=("quartile", "first"))
    by_q = {}
    for q in QUARTILES:
        r, t = rows[rows["quartile"] == q], tracts[tracts["quartile"] == q]
        by_q[q] = {"tract_mae": float(mean_absolute_error(t["y"], t["pred"])),
                   "row_mae": float(mean_absolute_error(r["y"], r["pred"])),
                   "mean_jobs_45": float(r["y"].mean()), "tracts": len(t)}
    tract_maes = [v["tract_mae"] for v in by_q.values()]
    row_maes = [v["row_mae"] for v in by_q.values()]
    return {"mae": float(mean_absolute_error(y, pred)), "r2": float(r2_score(y, pred)),
            "tract_mae": float(mean_absolute_error(tracts["y"], tracts["pred"])),
            "mae_by_income_quartile": by_q,
            "quartile_mae_ratio": ratio(tract_maes),
            "row_quartile_mae_ratio": ratio(row_maes)}


def ratio(maes: list[float]) -> float:
    """Worst over best; 1 when every group is perfect."""
    worst, best = max(maes), min(maes)
    if best == 0:
        return 1.0 if worst == 0 else float("inf")
    return float(worst / best)


def check_gates(metrics: dict, max_mae: float, max_ratio: float) -> list[str]:
    """Human-readable gate failures for the model that will be deployed (empty if it passes)."""
    failures = []
    if metrics["mae"] > max_mae:
        failures.append(f"MAE {metrics['mae']:,.0f} > threshold {max_mae:,.0f}")
    if metrics["quartile_mae_ratio"] > max_ratio:
        failures.append(f"worst/best income-quartile tract MAE ratio {metrics['quartile_mae_ratio']:.2f} "
                        f"> {max_ratio}")
    return failures


def git_sha() -> str:
    if sha := os.environ.get("GITHUB_SHA"):
        return sha
    try:
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                             text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True,
                               text=True, check=True).stdout.strip()
        return sha + ("-dirty" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def train(data_dir: Path, out_dir: Path, max_mae: float, max_ratio: float,
          n_splits: int = 5) -> tuple[dict, list[str]]:
    data_meta = json.loads((data_dir / "dataset_meta.json").read_text())
    for name, digest in data_meta["outputs"].items():
        if sha256(data_dir / name) != digest:
            raise SystemExit(f"{data_dir / name} does not match the hash in dataset_meta.json; "
                             "rebuild it with ml/build_dataset.py")
    df = pd.read_parquet(data_dir / "dataset.parquet")
    features = data_meta["features"]
    X, y, groups = df[features], df[LABEL], df["geoid"]
    quartile = income_quartiles(df)

    metrics = {}
    for name, model in make_models().items():
        pred = cross_val_predict_grouped(model, X, y, groups, n_splits)
        metrics[name] = evaluate(y, pred, quartile, groups)
        m = metrics[name]
        print(f"{name:>24}: MAE {m['mae']:>9,.0f}  R² {m['r2']:.3f}  tract MAE {m['tract_mae']:>9,.0f}  "
              f"quartile ratio {m['quartile_mae_ratio']:.2f} by tract, "
              f"{m['row_quartile_mae_ratio']:.2f} by row")
        for q, v in m["mae_by_income_quartile"].items():
            print(f"{'':>26}{q:<20} tract MAE {v['tract_mae']:>9,.0f}  row MAE {v['row_mae']:>9,.0f}  "
                  f"(mean jobs_45 {v['mean_jobs_45']:,.0f})")

    deployed = "hist_gradient_boosting"
    failures = check_gates(metrics[deployed], max_mae, max_ratio)

    final = make_models()[deployed].fit(X, y)
    out_dir.mkdir(parents=True, exist_ok=True)
    joblib.dump(final, out_dir / "model.joblib")
    meta = {
        "version": git_sha(),
        "model": deployed,
        "label": LABEL,
        "features": features,
        "data_hash": data_meta["input_hash"],
        "dataset_sha256": data_meta["outputs"]["dataset.parquet"],
        "tract_features_sha256": data_meta["outputs"]["tract_features.csv"],
        "service_date": data_meta["service_date"],
        "departure_window": ["07:00", "09:00"],
        "cv": {"scheme": f"GroupKFold(n_splits={n_splits}) by tract", "rows": len(df),
               "tracts": int(groups.nunique())},
        "metrics": metrics[deployed],
        "baseline_metrics": metrics["linear"],
        "gates": {"max_mae": max_mae, "max_quartile_mae_ratio": max_ratio, "passed": not failures,
                  "failures": failures},
        "sklearn_version": sklearn.__version__,
        "trained_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    }
    (out_dir / "model_meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    # The API's feature lookup table ships next to the model it was built with.
    (out_dir / "tract_features.csv").write_bytes((data_dir / "tract_features.csv").read_bytes())
    return meta, failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--out", type=Path, default=ARTIFACTS)
    parser.add_argument("--max-mae", type=float, default=MAX_MAE)
    parser.add_argument("--max-quartile-ratio", type=float, default=MAX_QUARTILE_RATIO)
    args = parser.parse_args(argv)

    meta, failures = train(args.data, args.out, args.max_mae, args.max_quartile_ratio)
    print(f"wrote {args.out / 'model.joblib'} (version {meta['version'][:12]}, "
          f"data {meta['data_hash'][:12]})")
    for f in failures:
        print(f"GATE FAILED: {f}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
