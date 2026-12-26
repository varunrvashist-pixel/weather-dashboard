"""
nightly_forecast.py - saves one fog forecast for the 7-10 am commute window.

Runs six times a night (7, 9, 11 pm, 1, 3, 5 am Pacific) from GitHub Actions.
Each run:
  1. reads the last 3 hours of the DIY station (DIY sheet, tab "Sheet1")
  2. applies the v1 Tempest calibration (same numbers as weather_app.py)
  3. gets the Open-Meteo model forecast for the coming night and morning
  4. runs Varun's three rules from fog_rules.py
  5. appends ONE row to the "Fog Forecasts" sheet (tab "Forecasts")

Rows are only ever appended, never edited: each row is the forecast exactly as
it was made at that time.

Written with AI assistance (Claude, Anthropic), Dec 2026: data plumbing only.
The fog rules themselves are in fog_rules.py, written by Varun.

Test without writing anything:   python nightly_forecast.py --dry-run
"""

import os
import sys
import json
import math
import base64
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import gspread
from google.oauth2.service_account import Credentials

import fog_rules  # Varun's rules

# ---------------- SETTINGS ----------------
TZ = ZoneInfo("America/Los_Angeles")

DIY_SHEET_ID = "1YdRqfRsdRBIKEtmVNGujmUIpSGTWbYyVejcGfbVcQbI"
DIY_TAB_NAME = "Sheet1"
FORECAST_SHEET_ID = os.getenv("FORECAST_SHEET_ID", "19f222ZvmDBxFAF1RHO5F5VZN3VrRojjbjY8wJlbFK30")
FORECAST_TAB_NAME = "Forecasts"

# Station location for the weather model (rounded to 2 decimals; exact values in the notebook)
LATITUDE = 37.51
LONGITUDE = -122.32
ELEVATION_M = 177

# Calibration v1 (must match weather_app.py)
CALIBRATION_VERSION = "v1 final (fit Nov 21-Dec 7, tested Dec 8-18)"
CALIBRATION_START = datetime(2026, 11, 21, 12, 0, tzinfo=TZ)
TEMP_OFFSET_F = -0.36
HUM_OFFSET_PCT = -3.11
PRESS_OFFSET_HPA = -3.72

# The six planned issue times (Pacific, 24-hour clock) and the commute window
ISSUE_HOURS = [19, 21, 23, 1, 3, 5]
WINDOW_START_HOUR = 7
WINDOW_END_HOUR = 10

STALE_MINUTES = 30   # station data older than this is flagged
AVG_MINUTES = 15     # "current" value = average of the last 15 minutes

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

# Column order of the saved row. Do not reorder once data is being saved.
COLUMNS = [
    "issue_slot", "run_time", "target_morning", "lead_hours",
    # station, raw
    "station_last_reading", "station_stale",
    "temp_raw_f", "hum_raw_pct", "press_raw_hpa",
    # station, calibrated
    "temp_cal_f", "hum_cal_pct", "press_cal_hpa",
    "dewpoint_cal_f", "gap_cal_f", "gap_change_3h_f", "press_change_3h_hpa",
    "wind_mph", "wind_max_1h_mph", "wind_dir_deg",
    # weather model (Open-Meteo)
    "model_low_f", "model_dewpoint_at_low_f", "model_low_minus_station_dew_f",
    "model_min_gap_window_f", "model_wind_window_mph", "model_wind_dir_window_deg",
    "model_low_cloud_window_pct", "model_min_visibility_window_km",
    # forecasts
    "station_rule", "model_rule", "combined_rule",
    "rules_version", "calibration_version", "notes",
    # added Dec 20, 2026 (new inputs; kept at the end so older rows line up)
    "hours_saturated_6h", "dewpoint_change_6h_f", "temp_drop_6h_f",
    "wind_max_6h_mph", "press_change_24h_hpa",
]
OUTPUT_COLUMNS = {"station_rule", "model_rule", "combined_rule",
                  "rules_version", "calibration_version", "notes"}
SATURATED_CAL_PCT = 96.5   # calibrated humidity when the sensor reads ~100%


# ---------------- HELPERS ----------------
def get_client():
    """Same key handling as logger.py: GitHub secret first, local file second."""
    b64_key = (os.getenv("GCP_KEY_BASE64") or "").strip()
    if b64_key:
        if b64_key.startswith("{"):          # secret pasted as plain JSON
            info = json.loads(b64_key)
        else:                                # secret stored as base64
            try:
                info = json.loads(base64.b64decode(b64_key).decode("utf-8"))
            except Exception:
                raise ValueError("GCP_KEY_BASE64 is not valid base64 of the key file. "
                                 "Re-create it with: base64 -i cloud_key.json | pbcopy")
        creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    elif os.path.exists("cloud_key.json"):
        creds = Credentials.from_service_account_file("cloud_key.json", scopes=SCOPES)
    else:
        raise FileNotFoundError("Missing Google credentials.")
    print("Using Google service account:", getattr(creds, "service_account_email", "unknown"))
    return gspread.authorize(creds)


def dew_point_f(temp_f, rh_pct):
    """Magnus formula. Returns dew point in F, or None if inputs are missing."""
    if temp_f is None or rh_pct is None or rh_pct <= 0:
        return None
    t_c = (temp_f - 32) / 1.8
    a, b = 17.62, 243.12
    g = math.log(rh_pct / 100.0) + a * t_c / (b + t_c)
    return (b * g / (a - g)) * 1.8 + 32


def mean_direction(degrees):
    """Average of compass directions (350 and 10 average to 0, not 180)."""
    d = pd.to_numeric(pd.Series(degrees), errors="coerce").dropna()
    if d.empty:
        return None
    r = d.apply(math.radians)
    ang = math.degrees(math.atan2(r.apply(math.sin).mean(), r.apply(math.cos).mean()))
    return ang % 360


def r1(x):
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else round(float(x), 1)


def issue_slot(now):
    """Nearest planned issue time (GitHub runs can start a few minutes late)."""
    best = None
    for h in ISSUE_HOURS:
        for day_shift in (-1, 0, 1):
            cand = (now + timedelta(days=day_shift)).replace(hour=h, minute=0, second=0, microsecond=0)
            if best is None or abs(cand - now) < abs(best - now):
                best = cand
    return best


def planned_slot(now):
    """The planned issue time for this run, and whether it is a test.

    GitHub passes the cron line that started the run in SCHEDULE (e.g. "13 9 * * *").
    Its hour (UTC) tells us which forecast this is, even if GitHub starts it late.
    Without SCHEDULE (manual run or a run on the Mac) we use the nearest planned
    time, and mark the run as a test if it's more than an hour away from one.
    """
    cron = (os.getenv("SCHEDULE") or "").split()
    if len(cron) >= 2 and cron[1].isdigit():
        utc_now = now.astimezone(ZoneInfo("UTC"))
        start = utc_now.replace(hour=int(cron[1]), minute=0, second=0, microsecond=0)
        if start > utc_now:
            start -= timedelta(days=1)
        return start.astimezone(TZ), False
    slot = issue_slot(now)
    return slot, abs(now - slot) > timedelta(minutes=60)


def slot_label(slot, test):
    return ("TEST " if test else "") + slot.strftime("%Y-%m-%d %H:%M")


def target_morning(slot):
    """Evening runs forecast tomorrow morning; after-midnight runs forecast this morning."""
    return (slot + timedelta(days=1)).date() if slot.hour >= 12 else slot.date()


# ---------------- STATION ----------------
def read_station(gc, now):
    ws = gc.open_by_key(DIY_SHEET_ID).worksheet(DIY_TAB_NAME)
    last_row = len(ws.col_values(1))          # rows with a timestamp
    first_row = max(2, last_row - 1600)       # ~26 hours of 1-minute rows
    rows = ws.get(f"A{first_row}:G{last_row}",
                  value_render_option="UNFORMATTED_VALUE",
                  date_time_render_option="FORMATTED_STRING")

    df = pd.DataFrame(rows).iloc[:, :7]
    df.columns = ["time", "temp", "hum", "press", "wind", "wind_dir_text", "wind_deg"][:df.shape[1]]
    df["time"] = pd.to_datetime(df["time"], errors="coerce")
    df = df.dropna(subset=["time"])
    df["time"] = df["time"].dt.tz_localize(TZ, ambiguous="NaT", nonexistent="NaT")
    for c in ["temp", "hum", "press", "wind", "wind_deg"]:
        if c in df:
            df[c] = pd.to_numeric(df[c], errors="coerce")

    # Calibration v1 (post-storm rows only), raw columns kept
    post = df["time"] >= CALIBRATION_START
    df["temp_cal"] = df["temp"].where(~post, df["temp"] + TEMP_OFFSET_F)
    df["hum_cal"] = df["hum"].where(~post, (df["hum"] + HUM_OFFSET_PCT).clip(0, 100))
    df["press_cal"] = df["press"].where(~post, df["press"] + PRESS_OFFSET_HPA)
    return df


def summarize_station(df, now):
    out = {}
    if df.empty:
        out["station_stale"] = True
        return out

    last = df["time"].max()
    out["station_last_reading"] = last.strftime("%Y-%m-%d %H:%M")
    out["station_stale"] = (now - last) > timedelta(minutes=STALE_MINUTES)

    cur = df[df["time"] > last - timedelta(minutes=AVG_MINUTES)]
    then = df[(df["time"] > last - timedelta(hours=3, minutes=AVG_MINUTES)) &
              (df["time"] <= last - timedelta(hours=3))]

    def m(frame, col):
        v = frame[col].mean() if col in frame and not frame.empty else None
        return None if v is None or pd.isna(v) else float(v)

    out["temp_raw_f"], out["hum_raw_pct"], out["press_raw_hpa"] = m(cur, "temp"), m(cur, "hum"), m(cur, "press")
    t, h, p = m(cur, "temp_cal"), m(cur, "hum_cal"), m(cur, "press_cal")
    out["temp_cal_f"], out["hum_cal_pct"], out["press_cal_hpa"] = t, h, p

    dp = dew_point_f(t, h)
    out["dewpoint_cal_f"] = dp
    out["gap_cal_f"] = None if dp is None else t - dp

    t3, h3, p3 = m(then, "temp_cal"), m(then, "hum_cal"), m(then, "press_cal")
    dp3 = dew_point_f(t3, h3)
    if dp is not None and dp3 is not None:
        out["gap_change_3h_f"] = (t - dp) - (t3 - dp3)
    if p is not None and p3 is not None:
        out["press_change_3h_hpa"] = p - p3

    out["wind_mph"] = m(cur, "wind")
    last_hour = df[df["time"] > last - timedelta(hours=1)]
    out["wind_max_1h_mph"] = None if last_hour.empty else float(last_hour["wind"].max())
    out["wind_dir_deg"] = mean_direction(cur["wind_deg"]) if "wind_deg" in cur else None

    # Longer-window inputs (added Dec 20)
    six = df[df["time"] > last - timedelta(hours=6)]
    if not six.empty:
        out["hours_saturated_6h"] = float((six["hum_cal"] >= SATURATED_CAL_PCT).mean() * 6)
        out["wind_max_6h_mph"] = float(six["wind"].max())
    then6 = df[(df["time"] > last - timedelta(hours=6, minutes=AVG_MINUTES)) &
               (df["time"] <= last - timedelta(hours=6))]
    t6, h6 = m(then6, "temp_cal"), m(then6, "hum_cal")
    dp6 = dew_point_f(t6, h6)
    if dp is not None and dp6 is not None:
        out["dewpoint_change_6h_f"] = dp - dp6
    if t is not None and t6 is not None:
        out["temp_drop_6h_f"] = t6 - t
    then24 = df[(df["time"] > last - timedelta(hours=24, minutes=AVG_MINUTES)) &
                (df["time"] <= last - timedelta(hours=24))]
    p24 = m(then24, "press_cal")
    if p is not None and p24 is not None:
        out["press_change_24h_hpa"] = p - p24
    return out


# ---------------- WEATHER MODEL ----------------
def read_model(slot, morning):
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": LATITUDE, "longitude": LONGITUDE,
        "elevation": ELEVATION_M,
        "hourly": ",".join([
            "temperature_2m", "dew_point_2m", "wind_speed_10m",
            "wind_direction_10m", "cloud_cover_low", "visibility",
        ]),
        "temperature_unit": "fahrenheit",
        "wind_speed_unit": "mph",
        "timezone": "America/Los_Angeles",
        "past_days": 1,
        "forecast_days": 3,
    }
    r = requests.get(url, params=params, timeout=30)
    r.raise_for_status()
    hourly = r.json()["hourly"]
    df = pd.DataFrame(hourly)
    df["time"] = pd.to_datetime(df["time"]).dt.tz_localize(TZ, ambiguous="NaT", nonexistent="NaT")

    win_start = datetime(morning.year, morning.month, morning.day, WINDOW_START_HOUR, tzinfo=TZ)
    win_end = datetime(morning.year, morning.month, morning.day, WINDOW_END_HOUR, tzinfo=TZ)

    night = df[(df["time"] >= slot) & (df["time"] <= win_end)]
    window = df[(df["time"] >= win_start) & (df["time"] <= win_end)]

    out = {}
    if not night.empty:
        i = night["temperature_2m"].idxmin()
        out["model_low_f"] = float(night.loc[i, "temperature_2m"])
        out["model_dewpoint_at_low_f"] = float(night.loc[i, "dew_point_2m"])
    if not window.empty:
        out["model_min_gap_window_f"] = float((window["temperature_2m"] - window["dew_point_2m"]).min())
        out["model_wind_window_mph"] = float(window["wind_speed_10m"].mean())
        out["model_wind_dir_window_deg"] = mean_direction(window["wind_direction_10m"])
        out["model_low_cloud_window_pct"] = float(window["cloud_cover_low"].mean())
        if window["visibility"].notna().any():
            out["model_min_visibility_window_km"] = float(window["visibility"].min()) / 1000.0
    return out


# ---------------- RULES ----------------
def run_rule(name, inputs):
    """Calls one of Varun's rules. A missing or broken rule is recorded, not fatal."""
    fn = getattr(fog_rules, name, None)
    if fn is None:
        return "NOT WRITTEN"
    try:
        result = str(fn(dict(inputs))).strip().lower()
        return result if result in ("fog", "mist", "clear") else f"BAD OUTPUT: {result}"
    except Exception as e:  # keep saving the inputs even if a rule crashes
        return f"ERROR: {type(e).__name__}"


# ---------------- MAIN ----------------
def main(dry_run=False):
    now = datetime.now(TZ)
    slot, test = planned_slot(now)
    morning = target_morning(slot)
    win_start = datetime(morning.year, morning.month, morning.day, WINDOW_START_HOUR, tzinfo=TZ)

    row = {c: None for c in COLUMNS}
    row["issue_slot"] = slot_label(slot, test)
    row["run_time"] = now.strftime("%Y-%m-%d %H:%M")
    row["target_morning"] = morning.isoformat()
    row["lead_hours"] = round((win_start - slot).total_seconds() / 3600, 1)
    row["calibration_version"] = CALIBRATION_VERSION
    row["rules_version"] = getattr(fog_rules, "RULES_VERSION", "not set")
    notes = []

    if test:
        notes.append("TEST RUN at an unscheduled time - ignore when scoring")
    late = (now - slot).total_seconds() / 60
    if not test and late > 30:
        notes.append(f"ran {late:.0f} min after the planned time")

    # Skip if this planned forecast was already saved (backup run after a successful one).
    book = ws = None
    if not dry_run and not test:
        try:
            book = get_client().open_by_key(FORECAST_SHEET_ID)
            ws = book.worksheet(FORECAST_TAB_NAME)
            if row["issue_slot"] in ws.col_values(1):
                print(f"Forecast for {row['issue_slot']} already saved; nothing to do.")
                return
        except gspread.WorksheetNotFound:
            pass

    gc = None
    try:
        gc = get_client()
        row.update(summarize_station(read_station(gc, now), now))
    except Exception as e:
        notes.append(f"station read failed: {type(e).__name__}")
        print("Station read problem:", type(e).__name__, e)

    try:
        row.update(read_model(slot, morning))
    except Exception as e:
        notes.append(f"model read failed: {type(e).__name__}")

    if row.get("model_low_f") is not None and row.get("dewpoint_cal_f") is not None:
        row["model_low_minus_station_dew_f"] = row["model_low_f"] - row["dewpoint_cal_f"]

    inputs = {k: row[k] for k in COLUMNS if k not in OUTPUT_COLUMNS}
    row["station_rule"] = run_rule("station_rule", inputs)
    row["model_rule"] = run_rule("model_rule", inputs)
    row["combined_rule"] = run_rule("combined_rule", inputs)
    row["notes"] = "; ".join(notes)

    values = []
    for c in COLUMNS:
        v = row[c]
        if isinstance(v, bool):
            v = "TRUE" if v else "FALSE"
        elif isinstance(v, float):
            v = r1(v)
        values.append("" if v is None else v)

    if dry_run or gc is None:
        for c, v in zip(COLUMNS, values):
            print(f"{c:32s} {v}")
        if gc is None:
            print("\nNOT SAVED: no Google connection.")
            if not dry_run:
                sys.exit(1)   # make GitHub show a red X
        return

    book = gc.open_by_key(FORECAST_SHEET_ID)
    try:
        ws = book.worksheet(FORECAST_TAB_NAME)
    except gspread.WorksheetNotFound:
        ws = book.add_worksheet(FORECAST_TAB_NAME, rows=2000, cols=len(COLUMNS))
    header = ws.row_values(1)
    if not header:
        ws.append_row(COLUMNS, value_input_option="RAW")
    elif len(header) < len(COLUMNS):          # new columns were added: extend the header
        if ws.col_count < len(COLUMNS):
            ws.add_cols(len(COLUMNS) - ws.col_count)
        ws.update(values=[COLUMNS], range_name="A1")
    ws.append_row(values, value_input_option="USER_ENTERED")
    print(f"Saved forecast for {row['target_morning']} issued {row['issue_slot']}: "
          f"station={row['station_rule']} model={row['model_rule']} combined={row['combined_rule']}")


if __name__ == "__main__":
    main(dry_run="--dry-run" in sys.argv)
