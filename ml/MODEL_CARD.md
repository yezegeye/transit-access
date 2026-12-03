# Model card: transit job access (jobs_45)

## What it does

Predicts how many Cook County jobs can be reached by CTA bus and 'L' within
45 minutes, door to door, from a City of Chicago census tract leaving at a
given minute between 7:00 and 9:00 AM on a weekday. It is a fast
approximation of the C++ router in this repository: the API answers in
milliseconds from tract features alone, where the router needs the full
timetable and about 25 ms per tract and departure.

**Intended use:** exploring and explaining transit access (which areas are
well or poorly served, roughly how much), and screening scenarios before
running the router. **Not for:** decisions about a specific tract or
household, service-change evaluation (the features do not see routes or
transfer connections), other cities, other times of day, or other feeds;
use the router for those.

## Data

- **Labels:** the router's exact count of jobs reachable within 45 minutes
  for each of 793 Chicago tracts x 121 departure times (every minute 7:00 to
  9:00, Wed 18 Nov 2026 schedule): 95,953 rows. Settings as in
  [docs/decisions.md](../docs/decisions.md): 800 m walk to and from stops,
  400 m between stops, 2-minute transfers, LODES 2024 jobs.
- **Features** (no routing needed): departure time; distance to the Loop;
  centroid lat/lon; stops within 400 m and 800 m; scheduled peak departures
  per hour at those stops; distance to the nearest 'L' station; population
  density; median household income.
- **Traceability:** `ml/data/dataset_meta.json` records SHA-256 of every
  input file (tracts, GTFS) and of the dataset; `model_meta.json` (served at
  `GET /model`) records the git SHA, those hashes and the metrics below.
  Training refuses a dataset whose hash doesn't match.

## Evaluation

5-fold cross-validation grouped by tract (`GroupKFold`): each tract appears
121 times, so a row-wise split would test on tracts seen in training.

| Model | MAE (jobs) | R² | Tract-average MAE |
|---|---|---|---|
| Linear regression (baseline) | 167,149 | 0.759 | 145,386 |
| HistGradientBoosting (deployed) | 82,915 | 0.897 | 56,536 |

For scale: the median row is 656,000 jobs; the range is 551 to 1.28 million.

### Error by income quartile

Quartiles of tract median household income, equal numbers of tracts, as in
the main analysis; the 19 tracts without an income estimate are left out.

| Income quartile | Mean jobs_45 | Tract-average MAE | Per-departure MAE |
|---|---|---|---|
| Q1 (lowest income) | 500,182 | 60,844 | 94,216 |
| Q2 | 435,522 | 60,063 | 93,075 |
| Q3 | 530,021 | 62,968 | 89,425 |
| Q4 (highest income) | 815,050 | 39,577 | 52,250 |
| **Worst / best** | | **1.59** | 1.80 |

**The model is about 1.6x less accurate for the three lower-income
quartiles than for the highest.** Two different things are behind the
per-departure and tract-average numbers:

- **Per departure, much of the gap is noise no model of these features can
  remove.** Even a perfect predictor of each tract's average over the window
  has a 2.1x per-departure gap (MAE 70k in Q1, 33k in Q4): lower-income
  tracts have less frequent service, so access swings more with whether a
  bus has just left. That is a finding about service, not the model.
- **Averaged over the window, the remaining 1.59x gap is the model's own
  bias.** The highest-income tracts cluster near the Loop and along the
  North Side 'L' lines, where distance and stop density explain access well;
  access on the South and West Sides depends more on specific routes and
  transfers the features don't capture. Adding centroid lat/lon cut this gap
  from 1.75x to 1.59x.

### CI gates

`ml/train.py` fails the build, and nothing deploys, if:

- MAE is over 92,000 (about 10% above the first run's 82,915); or
- the worst/best income-quartile **tract-average** MAE ratio is over 1.75.

The fairness gate uses tract averages because the per-departure ratio
mostly measures bus frequency (above). 1.75 blocks regressions from today's
1.59; the target is 1.5, to be tightened as the model improves.

## Limitations

- Inherits every limitation of the router (straight-line walks, one walk
  per transfer, fixed 2-minute transfers; see the README).
- One schedule (Sep-Nov 2026 CTA feed) and one weekday. New schedules
  change the labels; retrain (monitoring, planned for v2, will compare
  the model with fresh router runs and flag drift).
- Departure times outside 7:00-9:00 and tracts outside Chicago are refused
  (HTTP 400) rather than extrapolated.
- Median income is both a feature and the fairness grouping, and it does
  not help: without it, cross-validated MAE is 81,880 (vs 82,915) and the
  tract-average quartile ratio 1.49 (vs 1.59), meeting the 1.5 target. It
  stays in for now because the spec lists it; removing it is a one-line
  change to `TRACT_FEATURES` in `ml/build_dataset.py`.
- No Pace or Metra service, which matters most on the Far South and
  Northwest Sides.

## Ideas for closing the gap

Drop median income as a feature (above). Then add features that describe service rather than just proximity: frequency on the
best nearby route, number of distinct routes within 800 m, whether a
nearby route reaches the Loop without a transfer, and departures per hour at
rail stations specifically.
