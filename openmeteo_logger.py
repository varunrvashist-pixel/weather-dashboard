"""
openmeteo_logger.py - saves Open-Meteo's hour-by-hour forecast.

Runs at the same six times as nightly_forecast.py (7, 9, 11 pm, 1, 3, 5 am).
Each run saves one row per forecast hour, from the issue time to the end of
the target day (11 pm), into the "Open-Meteo Forecasts" sheet, tab "Hourly".

This keeps a full record of what the weather model predicted and when, so it
can later be compared with the station, the airport and the photos:
  - Open-Meteo's own fog call (weather codes 45 and 48)
  - the 7-10 am commute window
  - next-day high and low temperature, wind and rain

Rows are only ever appended, never edited.

Written with AI assistance (Claude, Anthropic), Dec 2026: data plumbing only.

Test without writing anything:   python openmeteo_logger.py --dry-run
"""

import os
import sys
from datetime import datetime, timedelta

import pandas as pd
import requests
import gspread

from nightly_forecast import (TZ, LATITUDE, LONGITUDE, ELEVATION_M, WINDOW_START_HOUR,
                              WINDOW_END_HOUR, get_client, planned_slot, slot_label,
                              target_morning)

OPENMETEO_SHEET_ID = os.getenv("OPENMETEO_SHEET_ID", "1Pm6Ojqvcy22UCX2fVQuc_zMgAR5xF78DPjOEFHkP0j4")
TAB_NAME = "Hourly"

HOURLY_VARS = [
    "temperature_2m", "dew_point_2m", "relative_humidity_2m",
    "wind_speed_10m", "wind_gusts_10m", "wind_direction_10m",
    "cloud_cover", "cloud_cover_low", "visibility", "weather_code",
    "precipitation", "precipitation_probability", "pressure_msl",
]

COLUMNS = [
    "issue_slot", "run_time", "target_morning", "forecast_time", "hours_ahead",
    "in_commute_window", "temp_f", "dewpoint_f", "gap_f", "rh_pct",
    "wind_mph", "gust_mph", "wind_dir_deg", "cloud_total_pct", "cloud_low_pct",
    "visibility_km", "weather_code", "model_says_fog",
    "precip_in", "precip_prob_pct", "pressure_msl_hpa", "notes",
]


def fetch():
    params = {
        "latitude": LATITUDE, "longitude": LONGITUDE,
        "elevation": ELEVATION_M,
        "hourly": ",".join(HOURLY_VARS),
        "temperature_unit": "fahrenheit",
        "wind_speed_unit": "mph",
        "precipitation_unit": "inch",
        "timezone": "America/Los_Angeles",
        "forecast_days": 3,
    }
    r = requests.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=30)
    r.raise_for_status()
    df = pd.DataFrame(r.json()["hourly"])
    df["time"] = pd.to_datetime(df["time"]).dt.tz_localize(TZ, ambiguous="NaT", nonexistent="NaT")
    return df


def num(v, digits=1):
    return "" if v is None or pd.isna(v) else round(float(v), digits)


def main(dry_run=False):
    now = datetime.now(TZ)
    slot, test = planned_slot(now)
    morning = target_morning(slot)
    label = slot_label(slot, test)
    late = (now - slot).total_seconds() / 60
    note = "TEST RUN at an unscheduled time - ignore" if test else (
        f"ran {late:.0f} min after the planned time" if late > 30 else "")

    ws = None
    if not dry_run and not test:
        book = get_client().open_by_key(OPENMETEO_SHEET_ID)
        try:
            ws = book.worksheet(TAB_NAME)
            if label in ws.col_values(1):
                print(f"Open-Meteo forecast for {label} already saved; nothing to do.")
                return
        except gspread.WorksheetNotFound:
            ws = None

    df = fetch()
    end = datetime(morning.year, morning.month, morning.day, 23, tzinfo=TZ)
    df = df[(df["time"] > slot) & (df["time"] <= end)]

    rows = []
    for _, h in df.iterrows():
        t = h["time"]
        code = h.get("weather_code")
        rows.append([
            label, now.strftime("%Y-%m-%d %H:%M"), morning.isoformat(),
            t.strftime("%Y-%m-%d %H:%M"),
            round((t - slot).total_seconds() / 3600, 1),
            "TRUE" if (t.date() == morning and WINDOW_START_HOUR <= t.hour <= WINDOW_END_HOUR) else "FALSE",
            num(h["temperature_2m"]), num(h["dew_point_2m"]),
            num(h["temperature_2m"] - h["dew_point_2m"]), num(h["relative_humidity_2m"], 0),
            num(h["wind_speed_10m"]), num(h["wind_gusts_10m"]), num(h["wind_direction_10m"], 0),
            num(h["cloud_cover"], 0), num(h["cloud_cover_low"], 0),
            "" if pd.isna(h["visibility"]) else round(float(h["visibility"]) / 1000, 2),
            "" if pd.isna(code) else int(code),
            "TRUE" if (not pd.isna(code) and int(code) in (45, 48)) else "FALSE",
            num(h["precipitation"], 2), num(h["precipitation_probability"], 0),
            num(h["pressure_msl"]), note,
        ])

    if dry_run:
        print(" | ".join(COLUMNS))
        for r in rows[:5]:
            print(" | ".join(str(v) for v in r))
        print(f"... {len(rows)} rows would be saved (issue {label}, target {morning}).")
        return

    if ws is None:
        book = get_client().open_by_key(OPENMETEO_SHEET_ID)
        try:
            ws = book.worksheet(TAB_NAME)
        except gspread.WorksheetNotFound:
            ws = book.add_worksheet(TAB_NAME, rows=5000, cols=len(COLUMNS))
    if not ws.row_values(1):
        ws.append_row(COLUMNS, value_input_option="RAW")
    ws.append_rows(rows, value_input_option="USER_ENTERED")
    print(f"Saved {len(rows)} Open-Meteo forecast hours (issue {label}, target {morning}).")


if __name__ == "__main__":
    main(dry_run="--dry-run" in sys.argv)
