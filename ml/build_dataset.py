"""Training data for the transit access model.

One row per (Chicago origin tract, departure time): the jobs reachable from
the tract within 30 and 45 minutes when leaving at that minute, computed by
the C++ router with exactly the settings of analysis/job_access.py, plus
features that can be computed without running the router:

- dep_min_after_6am: departure time, minutes after 6:00 AM
- dist_loop_km: tract centroid to the Loop (State & Madison)
- stops_400m, stops_800m: transit stops within 400 m and 800 m of the centroid
- deps_per_hr_400m, deps_per_hr_800m: scheduled departures per hour at those
  stops in the morning peak (7-9 AM on the service date)
- dist_rail_km: centroid to the nearest 'L' station
- lat, lon: the tract's population-weighted centroid (tells the North Side
  from the South Side at the same distance from the Loop)
- pop_density_km2, median_income: from the census join in prep_data.py

Run from the repository root after analysis/prep_data.py and a build:

    python ml/build_dataset.py

Writes ml/data/dataset.parquet (training rows), ml/data/tract_features.csv
(the per-tract lookup table the API serves from) and ml/data/dataset_meta.json
(SHA-256 of every input file and of the outputs, so a model can be traced to
its data).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from analysis.job_access import GTFS_DIR, PROCESSED, Scenario, import_router  # noqa: E402

OUT = ROOT / "ml" / "data"

LOOP = (41.8820, -87.6278)  # State & Madison, the origin of Chicago's street grid
PEAK = (7 * 3600, 9 * 3600)  # departures counted in [7:00, 9:00)
THRESHOLDS_MIN = (30, 45)

TRACT_FEATURES = [
    "dist_loop_km",
    "stops_400m",
    "stops_800m",
    "deps_per_hr_400m",
    "deps_per_hr_800m",
    "dist_rail_km",
    "lat",
    "lon",
    "pop_density_km2",
    "median_income",
]
FEATURES = ["dep_min_after_6am", *TRACT_FEATURES]
LABELS = [f"jobs_{m}" for m in THRESHOLDS_MIN]

GTFS_INPUTS = ["stops.txt", "stop_times.txt", "trips.txt", "calendar.txt", "calendar_dates.txt"]


def haversine_km(lat1, lon1, lat2, lon2) -> np.ndarray:
    """Great-circle distance in km; broadcasts like numpy."""
    lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
    a = (np.sin((lat2 - lat1) / 2) ** 2
         + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2)
    return 2 * 6371.0088 * np.arcsin(np.sqrt(a))


def active_service_ids(gtfs_dir: Path, date: datetime.date) -> set[str]:
    """service_ids running on `date`: calendar.txt weekday patterns within
    their date range, plus calendar_dates.txt additions, minus removals."""
    ymd = int(date.strftime("%Y%m%d"))
    weekday = date.strftime("%A").lower()
    active: set[str] = set()
    cal_path = gtfs_dir / "calendar.txt"
    if cal_path.exists():
        cal = pd.read_csv(cal_path, dtype={"service_id": str})
        on = (cal[weekday] == 1) & (cal["start_date"] <= ymd) & (cal["end_date"] >= ymd)
        active |= set(cal.loc[on, "service_id"])
    dates_path = gtfs_dir / "calendar_dates.txt"
    if dates_path.exists():
        ex = pd.read_csv(dates_path, dtype={"service_id": str})
        ex = ex[ex["date"] == ymd]
        active |= set(ex.loc[ex["exception_type"] == 1, "service_id"])
        active -= set(ex.loc[ex["exception_type"] == 2, "service_id"])
    return active


def gtfs_seconds(hhmmss: pd.Series) -> pd.Series:
    """'25:10:00' -> 90600; GTFS times may pass 24:00."""
    parts = hhmmss.str.strip().str.split(":", expand=True).astype(int)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def stops_with_peak_service(gtfs_dir: Path, date: datetime.date,
                            peak: tuple[int, int] = PEAK) -> pd.DataFrame:
    """Boardable stops with coordinates, departures per hour in the peak
    window on `date`, and whether the stop is an 'L' station.

    Stations (location_type 1) are where rail lines stop in CTA's feed; their
    platforms (child stops) carry the departures. Bus and rail stops both
    count in the stop and departure features."""
    stops = pd.read_csv(gtfs_dir / "stops.txt", dtype={"stop_id": str, "parent_station": str})
    if "location_type" not in stops:
        stops["location_type"] = 0
    stops["location_type"] = stops["location_type"].fillna(0).astype(int)

    trips = pd.read_csv(gtfs_dir / "trips.txt", dtype={"trip_id": str, "service_id": str},
                        usecols=["trip_id", "service_id"])
    running = set(trips.loc[trips["service_id"].isin(active_service_ids(gtfs_dir, date)), "trip_id"])
    st = pd.read_csv(gtfs_dir / "stop_times.txt", usecols=["trip_id", "departure_time", "stop_id"],
                     dtype={"trip_id": str, "stop_id": str, "departure_time": str})
    st = st[st["trip_id"].isin(running)]
    secs = gtfs_seconds(st["departure_time"])
    st = st[(secs >= peak[0]) & (secs < peak[1])]
    hours = (peak[1] - peak[0]) / 3600
    per_hour = st.groupby("stop_id").size() / hours

    boardable = stops[stops["location_type"] == 0].copy()
    boardable["deps_per_hr"] = boardable["stop_id"].map(per_hour).fillna(0.0)
    stations = stops[stops["location_type"] == 1]
    return boardable[["stop_id", "stop_lat", "stop_lon", "deps_per_hr"]].reset_index(drop=True), \
        stations[["stop_id", "stop_lat", "stop_lon"]].reset_index(drop=True)


def tract_features(tracts: pd.DataFrame, stops: pd.DataFrame, stations: pd.DataFrame) -> pd.DataFrame:
    """One row per tract: geoid plus TRACT_FEATURES."""
    lat = tracts["lat"].to_numpy()[:, None]
    lon = tracts["lon"].to_numpy()[:, None]
    d_stop = haversine_km(lat, lon, stops["stop_lat"].to_numpy()[None, :],
                          stops["stop_lon"].to_numpy()[None, :])
    deps = stops["deps_per_hr"].to_numpy()
    out = pd.DataFrame({"geoid": tracts["geoid"].to_numpy()})
    out["dist_loop_km"] = haversine_km(tracts["lat"], tracts["lon"], *LOOP).to_numpy()
    for radius_m in (400, 800):
        within = d_stop <= radius_m / 1000
        out[f"stops_{radius_m}m"] = within.sum(axis=1)
        out[f"deps_per_hr_{radius_m}m"] = within.astype(float) @ deps
    if len(stations):
        d_rail = haversine_km(lat, lon, stations["stop_lat"].to_numpy()[None, :],
                              stations["stop_lon"].to_numpy()[None, :])
        out["dist_rail_km"] = d_rail.min(axis=1)
    else:
        out["dist_rail_km"] = np.nan
    out["lat"] = tracts["lat"].to_numpy()
    out["lon"] = tracts["lon"].to_numpy()
    land_km2 = tracts["land_m2"].to_numpy() / 1e6
    out["pop_density_km2"] = np.where(land_km2 > 0, tracts["population"].to_numpy() / land_km2, np.nan)
    out["median_income"] = tracts["median_income"].to_numpy()
    return out[["geoid", *TRACT_FEATURES]]


def jobs_by_departure(tr, tt, origins: np.ndarray, destinations: np.ndarray, jobs: np.ndarray,
                      scenario: Scenario, thresholds_min=THRESHOLDS_MIN,
                      chunk: int = 64) -> dict[int, np.ndarray]:
    """{minutes: (n_origins, n_departures) jobs reachable within `minutes`
    leaving at each departure time}. Origins go in chunks so the
    (origins x departures x destinations) array never sits in memory whole."""
    n_dep = len(scenario.departures)
    out = {m: np.empty((len(origins), n_dep), dtype=np.int64) for m in thresholds_min}
    jobs = jobs.astype(np.float64)
    for start in range(0, len(origins), chunk):
        block = tr.travel_time_matrix(
            tt, origins[start:start + chunk], destinations, scenario.departures,
            max_access_m=scenario.access_walk_m, walk_speed_mps=scenario.walk_speed_mps,
            max_travel_time=max(thresholds_min) * 60)
        for m in thresholds_min:
            out[m][start:start + chunk] = np.rint((block <= m * 60) @ jobs).astype(np.int64)
    return out


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def combined_hash(file_hashes: dict[str, str]) -> str:
    """One hash over named file hashes, independent of dict order."""
    text = "\n".join(f"{name} {digest}" for name, digest in sorted(file_hashes.items()))
    return hashlib.sha256(text.encode()).hexdigest()


def build(tracts_csv: Path, gtfs_dir: Path, scenario: Scenario) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(dataset, tract feature table)."""
    tracts = pd.read_csv(tracts_csv, dtype={"geoid": str}).dropna(subset=["lat", "lon"])
    origins = tracts[tracts["in_chicago"]].reset_index(drop=True)
    destinations = tracts.reset_index(drop=True)

    t0 = time.time()
    stops, stations = stops_with_peak_service(gtfs_dir, scenario.service_date)
    feats = tract_features(origins, stops, stations)
    print(f"features for {len(feats)} tracts from {len(stops):,} stops and {len(stations)} "
          f"stations in {time.time() - t0:.1f} s", file=sys.stderr)

    tr = import_router()
    tt = tr.Timetable.from_gtfs_dir(gtfs_dir, date=scenario.service_date)
    if tt.num_connections == 0:
        raise SystemExit(f"no service in {gtfs_dir} on {scenario.service_date}")
    tt.generate_footpaths(scenario.transfer_walk_m, scenario.walk_speed_mps)
    tt.min_transfer_time = scenario.min_transfer_s

    t0 = time.time()
    labels = jobs_by_departure(tr, tt, origins[["lat", "lon"]].to_numpy(),
                               destinations[["lat", "lon"]].to_numpy(),
                               destinations["jobs"].to_numpy(), scenario)
    print(f"routed {len(origins)} origins x {len(scenario.departures)} departures in "
          f"{time.time() - t0:.1f} s", file=sys.stderr)

    n_dep = len(scenario.departures)
    rows = pd.DataFrame({
        "geoid": np.repeat(origins["geoid"].to_numpy(), n_dep),
        "dep_min_after_6am": np.tile((np.array(scenario.departures) - 6 * 3600) // 60, len(origins)),
    })
    for m, values in labels.items():
        rows[f"jobs_{m}"] = values.ravel()  # row-major: origin, then departure
    dataset = rows.merge(feats, on="geoid", how="left", validate="m:1")
    return dataset[["geoid", *FEATURES, *LABELS]], feats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tracts", type=Path, default=PROCESSED / "cook_tracts.csv")
    parser.add_argument("--gtfs", type=Path, default=GTFS_DIR)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args(argv)

    scenario = Scenario()
    dataset, feats = build(args.tracts, args.gtfs, scenario)

    args.out.mkdir(parents=True, exist_ok=True)
    dataset_path = args.out / "dataset.parquet"
    features_path = args.out / "tract_features.csv"
    dataset.to_parquet(dataset_path, index=False)
    feats.to_csv(features_path, index=False)

    inputs = {"cook_tracts.csv": sha256(args.tracts),
              **{f"gtfs/{name}": sha256(args.gtfs / name) for name in GTFS_INPUTS
                 if (args.gtfs / name).exists()}}
    meta = {
        "input_hash": combined_hash(inputs),
        "inputs": inputs,
        "outputs": {"dataset.parquet": sha256(dataset_path),
                    "tract_features.csv": sha256(features_path)},
        "rows": len(dataset),
        "tracts": int(dataset["geoid"].nunique()),
        "departures": len(scenario.departures),
        "service_date": scenario.service_date.isoformat(),
        "features": FEATURES,
        "labels": LABELS,
        "built_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
    }
    (args.out / "dataset_meta.json").write_text(json.dumps(meta, indent=2) + "\n")

    print(f"wrote {len(dataset):,} rows ({meta['tracts']} tracts x {meta['departures']} departures) "
          f"to {dataset_path}; input hash {meta['input_hash'][:12]}")
    print(dataset[LABELS].describe().round(0).to_string())
    return 0


if __name__ == "__main__":
    sys.exit(main())
