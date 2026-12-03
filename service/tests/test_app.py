import json

import joblib
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from sklearn.linear_model import LinearRegression

from service.app import create_app

FEATURES = ["dep_min_after_6am", "dist_loop_km"]


@pytest.fixture
def client(tmp_path):
    # A tiny stand-in model: jobs_45 = 1000 * dep_min_after_6am - 10000 * dist_loop_km + 500000.
    X = pd.DataFrame({"dep_min_after_6am": [60, 120, 180, 60], "dist_loop_km": [1, 2, 3, 10]})
    y = 1000 * X["dep_min_after_6am"] - 10000 * X["dist_loop_km"] + 500000
    joblib.dump(LinearRegression().fit(X, y), tmp_path / "model.joblib")
    (tmp_path / "model_meta.json").write_text(json.dumps({"version": "abc123", "features": FEATURES}))
    pd.DataFrame({"geoid": ["17031010100", "17031010201"], "dist_loop_km": [2.0, 60.0]}) \
        .to_csv(tmp_path / "tract_features.csv", index=False)
    return TestClient(create_app(tmp_path))


def test_predict(client):
    r = client.post("/predict", json={"tract_id": "17031010100", "departure_time": "07:30"})
    assert r.status_code == 200
    # 07:30 is 90 minutes after 6:00.
    assert r.json() == {"jobs_45": 1000 * 90 - 20000 + 500000, "model_version": "abc123"}


def test_predict_never_negative(client):
    r = client.post("/predict", json={"tract_id": "17031010201", "departure_time": "07:00"})
    assert r.json()["jobs_45"] == 0


@pytest.mark.parametrize("body", [
    {"tract_id": "17031999999", "departure_time": "08:00"},  # unknown tract
    {"tract_id": "17031010100", "departure_time": "06:59"},  # before the window
    {"tract_id": "17031010100", "departure_time": "09:01"},  # after it
    {"tract_id": "17031010100", "departure_time": "8am"},    # not HH:MM
    {"tract_id": "17031010100"},                             # missing field
])
def test_bad_inputs_are_400(client, body):
    r = client.post("/predict", json=body)
    assert r.status_code == 400
    assert "detail" in r.json()


def test_window_edges_accepted(client):
    for t in ("07:00", "09:00"):
        assert client.post("/predict", json={"tract_id": "17031010100", "departure_time": t}).status_code == 200


def test_health_and_model(client):
    assert client.get("/health").json() == {"status": "ok", "model_version": "abc123"}
    assert client.get("/model").json()["features"] == FEATURES


def test_requests_logged_as_json(client, capsys):
    client.post("/predict", json={"tract_id": "17031010100", "departure_time": "08:00"})
    line = [l for l in capsys.readouterr().out.splitlines() if '"/predict"' in l][-1]
    event = json.loads(line)
    assert event["tract_id"] == "17031010100" and event["departure_time"] == "08:00"
    assert event["jobs_45"] == 1000 * 120 - 20000 + 500000
    assert event["status"] == 200 and event["model_version"] == "abc123"
    assert event["latency_ms"] >= 0
