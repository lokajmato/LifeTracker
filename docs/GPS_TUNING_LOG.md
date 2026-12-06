# GPS & Overland Tuning Log

Append-only engineering journal tracking real-world iOS Overland GPS anomalies, root causes, clustering fixes, and regression tests so future debugging never repeats past mistakes.

---

## Incident 1 — Missing Ongoing End-of-Day Stay (Significant Mode)
- **Date:** 2026-12-04 (commit `5b5f631`)
- **Symptom:** Staying at home or onsite after arrival produced zero stay segments because iOS Significant Location mode only emits points upon arrival and emits no periodic heartbeats while stationary.
- **Raw GPS Pattern:** One or two points within 10 minutes at arrival, followed by hours of silence until the end of the day.
- **Root Cause:** `cluster_day_points` required two points >= 15 min apart inside the cluster; a trailing cluster spanning < 15 min had no closing timestamp.
- **Fix (Rule A):** Added `ongoing_until_utc` to close an open trailing non-driving cluster when no later point > 1500 m away proves departure.
- **Regression Test:** `tests/test_location_processor.py::test_cluster_ongoing_stay_with_significant_mode`

---

## Incident 2 — False Stays While Driving & Missed Stays Followed by Departure Gap
- **Date:** 2026-12-05 (commit `7cde72d`)
- **Symptom:** Slow highway/traffic points got turned into stays, while real factory stays with a short arrival cluster and hours of silence until departure were dropped.
- **Raw GPS Pattern:**
  - False stays: Points tagged `driving` / `speed >= 3.0 m/s` at the end of the day extended by Rule A.
  - Missed stays: Stationary arrival points (`13:45`–`13:56`) followed by 3.5h silence and then a driving departure point (`17:23`).
- **Root Cause:** Rule A extended driving points; no forward-gap inference existed to bridge from the arrival cluster to the first distant departure point.
- **Fix (Rule B & Driving Guards):** Excluded clusters with `driving`/`speed >= 3.0 m/s` from stay detection, added departure proof (`> 1500 m`), and added forward silence inference (`STAY_DEPARTURE_GAP_MIN_SECONDS = 20 min`).
- **Regression Test:** `tests/test_location_processor.py::test_significant_mode_stay_and_no_fake_driving_stay`

---

## Incident 3 — Single-Point `CLVisit` Date Parsing & Roundtrip Merging
- **Date:** 2026-12-05 (commit `4270b86`)
- **Symptom:** A client visit (Danfoss, Považská Bystrica) emitted only a single `CLVisit` point (`speed=None, motions=[]`) with arrival/departure dates in Overland properties, collapsing the outbound and return drive into one merged segment or misassigning overnight visits.
- **Raw GPS Pattern:** Single accurate `CLVisit` point (`acc=25m, speed=None, motions=[]`) between two driving trajectories, plus `arrival_date`/`departure_date` metadata.
- **Root Cause:** Ingest ignored `arrival_date`/`departure_date`, and Rule B required `end_idx > i` (at least 2 points in the cluster).
- **Fix:** Parse Overland `arrival_date`/`departure_date` in `app/api/ingest.py` (`_extract_overland_timestamps`) and allow single-point stationary/`CLVisit` clusters (`_is_visit_or_stationary_point`) in Rule B.
- **Regression Test:** `tests/test_location_processor.py::test_single_visit_point_stay_splits_roundtrip_travel`, `tests/test_ingest_security.py::test_ingest_gps_overland_visit_arrival_and_departure_dates`

---

## Incident 4 — Whole-Day Onsite Work Reported as 11h Travel (`DK Fontána`)
- **Date:** 2026-12-06
- **Symptom:** User drove to Dolný Kubín (Fontána) in the morning, worked onsite all day (~9h 47m), and drove to Žilina in the evening. Telegram `/review` reported `07:02–18:02 (11 h 01 m, 60.1 km): presun / travel`.
- **Raw GPS Pattern:**
  ```text
  07:02:08Z  49.36108, 19.41636  acc=15m    ["stationary", "visit"]  (Lokca departure)
  07:03:13Z  49.36596, 19.40986  acc=33m    ["driving"]
  07:08..19  ...                 acc>1600m  ["driving"]              (filtered by MAX_ACCURACY_M)
  07:25:25Z  49.22852, 19.30351  acc=1336m  ["walking"]              (arrival at DK, filtered out!)
  --- 9h 47m indoor silence ---
  17:12:22Z  49.22944, 19.30486  acc=27m    ["stationary", "visit"]  (departure-emitted CLVisit!)
  17:15:33Z  49.21493, 19.29109  acc=1414m  []
  17:20:34Z  49.20322, 19.23044  acc=5m     16m/s ["driving"]        (8m 12s after CLVisit)
  18:02:56Z  49.20542, 18.73839  acc=25m    ["walking"]              (Žilina arrival)
  ```
- **Root Cause:**
  1. Arrival at DK (`07:25:25Z`) had coarse accuracy (`1336 m > 150 m`), so it was dropped from `valid`.
  2. iOS emitted the accurate `CLVisit` (`17:12:22Z`) upon **departure** rather than arrival.
  3. Rule B only checked the **forward** gap (`17:12:22Z -> 17:20:34Z` = 8 min < 20 min) and completely ignored the **9h 47m backward silence** preceding `17:12:22Z`.
- **Fix (Rule C — Backward Silence / Departure-Emitted Stay Inference):**
  - When a stationary/`CLVisit` point was not already extended forward by Rule A/B, inspect the latest preceding point in `all_sorted` (even coarse-accuracy arrival points).
  - If the backward gap is >= 20 min:
    - **Case C1:** If `prev_pt` is within `max(STAY_RADIUS_M, prev_pt.accuracy_m)` (~same location), infer stay start = `prev_pt.ts`.
    - **Case C2:** Otherwise infer `prev_pt.ts + est_travel_sec` (clamped by previous stay end).
  - Pass `end_override=(stay.started_at)` to `_build_travel_segment` for leading and inter-stay travel so outbound travel ends cleanly when the stay starts.
- **Regression Test:** `tests/test_location_processor.py::test_departure_emitted_clvisit_after_coarse_arrival_and_long_silence`

---

## Template for Future Incidents
```markdown
## Incident N — Short Title
- **Date:** YYYY-MM-DD
- **Symptom:** ...
- **Raw GPS Pattern:** ...
- **Root Cause:** ...
- **Fix:** ...
- **Regression Test:** ...
```
