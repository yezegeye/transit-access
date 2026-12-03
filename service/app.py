"""Transit access prediction API.

    POST /predict  {"tract_id": "17031010100", "departure_time": "07:30"}
                   -> {"jobs_45": 412345, "model_version": "<git sha>"}
    GET  /health   -> {"status": "ok", "model_version": ...}
    GET  /model    -> contents of model_meta.json

The model, its metadata and the per-tract feature table (built by
ml/build_dataset.py) are read from MODEL_DIR (default ml/artifacts). Every
request is logged to stdout as one JSON line; the monitoring job reads these.

Run locally:  uvicorn service.app:app --port 8080
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

import joblib
import pandas as pd
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

DEFAULT_MODEL_DIR = Path(__file__).resolve().parents[1] / "ml" / "artifacts"
WINDOW = (7 * 60, 9 * 60)  # departures the model was trained on, minutes after midnight
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

class PredictRequest(BaseModel):
    tract_id: str
    departure_time: str  # "HH:MM", 07:00 to 09:00


class PredictResponse(BaseModel):
    jobs_45: int
    model_version: str


class Model:
    def __init__(self, model_dir: Path):
        self.meta = json.loads((model_dir / "model_meta.json").read_text())
        self.estimator = joblib.load(model_dir / "model.joblib")
        self.features = self.meta["features"]
        table = pd.read_csv(model_dir / "tract_features.csv", dtype={"geoid": str})
        self.tracts = table.set_index("geoid")
        self.version = self.meta["version"]

    def predict(self, tract_id: str, minutes_after_midnight: int) -> int:
        row = self.tracts.loc[[tract_id]].copy()
        row["dep_min_after_6am"] = minutes_after_midnight - 6 * 60
        return max(0, round(float(self.estimator.predict(row[self.features])[0])))


class BadRequest(Exception):
    def __init__(self, detail: str):
        self.detail = detail


def parse_departure(text: str) -> int:
    """'07:30' -> 450 minutes after midnight, if inside the trained window."""
    m = TIME_RE.match(text.strip())
    if not m:
        raise BadRequest(f"departure_time must be HH:MM, got {text!r}")
    minutes = int(m.group(1)) * 60 + int(m.group(2))
    if not WINDOW[0] <= minutes <= WINDOW[1]:
        raise BadRequest("departure_time must be between 07:00 and 09:00, the window the model "
                         f"was trained on; got {text!r}")
    return minutes


def log_event(**fields) -> None:
    """One JSON object per line on stdout (CloudWatch Logs on Lambda)."""
    print(json.dumps({"ts": time.time(), **fields}, default=str), file=sys.stdout, flush=True)


def create_app(model_dir: Path | None = None) -> FastAPI:
    model = Model(Path(model_dir or os.environ.get("MODEL_DIR", DEFAULT_MODEL_DIR)))
    app = FastAPI(title="Chicago transit access model", version=model.version)

    @app.exception_handler(BadRequest)
    async def bad_request(request: Request, exc: BadRequest):
        return JSONResponse(status_code=400, content={"detail": exc.detail})

    @app.exception_handler(RequestValidationError)
    async def invalid_body(request: Request, exc: RequestValidationError):
        # Malformed bodies are client errors too: one status code for every bad input.
        errors = [{"loc": e.get("loc"), "msg": e.get("msg")} for e in exc.errors()]
        return JSONResponse(status_code=400, content={"detail": errors})

    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        start = time.perf_counter()
        response = await call_next(request)
        event = {"path": request.url.path, "method": request.method,
                 "status": response.status_code,
                 "latency_ms": round((time.perf_counter() - start) * 1000, 2),
                 "model_version": model.version}
        event.update(getattr(request.state, "log", {}))
        log_event(**event)
        return response

    @app.post("/predict", response_model=PredictResponse)
    def predict(body: PredictRequest, request: Request) -> PredictResponse:
        request.state.log = {"tract_id": body.tract_id, "departure_time": body.departure_time}
        if body.tract_id not in model.tracts.index:
            raise BadRequest(f"unknown tract_id {body.tract_id!r}: expected an 11-digit "
                             "City of Chicago census tract GEOID (2020)")
        jobs = model.predict(body.tract_id, parse_departure(body.departure_time))
        request.state.log["jobs_45"] = jobs
        return PredictResponse(jobs_45=jobs, model_version=model.version)

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "model_version": model.version}

    @app.get("/model")
    def model_info() -> dict:
        return model.meta

    return app


def __getattr__(name: str):
    # `uvicorn service.app:app` builds the app on first access, so importing
    # this module (as the tests do) does not need a trained model on disk.
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
