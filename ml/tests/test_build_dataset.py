import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from analysis.job_access import Scenario
from ml.build_dataset import (active_service_ids, combined_hash, haversine_km, jobs_by_departure,
                              stops_with_peak_service, tract_features)

TINY = Path(__file__).resolve().parents[2] / "data" / "fixtures" / "tiny"
WEDNESDAY = datetime.date(2026, 11, 18)
THANKSGIVING = datetime.date(2026, 11, 26)


def test_haversine_one_degree_of_latitude():
    assert abs(haversine_km(0.0, 0.0, 1.0, 0.0) - 111.2) < 0.1


def test_active_service_ids_applies_calendar_dates():
    assert active_service_ids(TINY, WEDNESDAY) == {"WEEKDAY"}
    assert active_service_ids(TINY, THANKSGIVING) == {"HOLIDAY"}
    assert active_service_ids(TINY, datetime.date(2026, 11, 21)) == {"SATURDAY"}


def test_peak_departures_count_only_running_trips():
    # Weekday 8-9 AM: T1 departs A, B, C; T2 departs B, D. T3 (Saturday), T4 (holiday) don't run.
    stops, stations = stops_with_peak_service(TINY, WEDNESDAY, peak=(8 * 3600, 9 * 3600))
    per_hour = dict(zip(stops["stop_id"], stops["deps_per_hr"]))
    assert per_hour == {"A": 1, "B": 2, "C": 1, "D": 1, "E": 0}
    assert stations.empty  # no location_type column: no rail stations


def test_tract_features_counts_stops_and_service_within_radius():
    stops = pd.DataFrame({"stop_id": ["a", "b", "c"], "stop_lat": [0.0, 0.0, 0.0],
                          "stop_lon": [0.0, 0.005, 0.02], "deps_per_hr": [10.0, 4.0, 7.0]})
    stations = pd.DataFrame({"stop_id": ["s"], "stop_lat": [0.0], "stop_lon": [0.009]})
    tracts = pd.DataFrame({"geoid": ["t1"], "lat": [0.0], "lon": [0.0], "land_m2": [2e6],
                           "population": [3000], "median_income": [50000.0]})
    f = tract_features(tracts, stops, stations).iloc[0]
    # b is ~556 m away, c ~2.2 km.
    assert (f["stops_400m"], f["stops_800m"]) == (1, 2)
    assert (f["deps_per_hr_400m"], f["deps_per_hr_800m"]) == (10.0, 14.0)
    assert abs(f["dist_rail_km"] - 1.0) < 0.01
    assert f["pop_density_km2"] == 1500


def test_jobs_by_departure_on_tiny_feed():
    import transit_router as tr

    tt = tr.Timetable.from_gtfs_dir(TINY)
    a, c, d = (0.0, 0.0), (0.0, 0.02), (0.01, 0.01)
    # Leaving A at 08:00, 08:01, 08:02 reaches D in 25, 39, 38 min (test_job_access.py).
    scenario = Scenario(window_start=8 * 3600, window_end=8 * 3600 + 120, access_walk_m=100)
    out = jobs_by_departure(tr, tt, np.array([a]), np.array([a, d]), np.array([5, 100]),
                            scenario, thresholds_min=(30, 45), chunk=1)
    assert out[30].tolist() == [[105, 5, 5]]
    assert out[45].tolist() == [[105, 105, 105]]


def test_combined_hash_ignores_order_but_not_content():
    assert combined_hash({"a": "1", "b": "2"}) == combined_hash({"b": "2", "a": "1"})
    assert combined_hash({"a": "1", "b": "2"}) != combined_hash({"a": "1", "b": "3"})
