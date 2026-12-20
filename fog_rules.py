"""
fog_rules.py - Varun's three fog forecast rules.

Each rule gets a dictionary called `x` with the inputs saved by
nightly_forecast.py, and must return exactly one word: "fog", "mist" or "clear".
A missing value is None, so check for None before comparing.

Inputs you can use (temperatures in F, wind in mph, pressure in hPa):
  Station (calibrated):  x["temp_cal_f"], x["hum_cal_pct"], x["dewpoint_cal_f"],
                         x["gap_cal_f"]            (temperature minus dew point now)
                         x["gap_change_3h_f"]      (negative = gap closing)
                         x["press_change_3h_hpa"], x["wind_mph"], x["wind_max_1h_mph"],
                         x["wind_dir_deg"], x["station_stale"] (True if data is old)
  Weather model:         x["model_low_f"]          (forecast low before 10 am)
                         x["model_low_minus_station_dew_f"]
                         x["model_min_gap_window_f"]  (smallest temp - dew point, 7-10 am)
                         x["model_wind_window_mph"], x["model_wind_dir_window_deg"],
                         x["model_low_cloud_window_pct"], x["model_min_visibility_window_km"]
  Timing:                x["lead_hours"]           (hours before 7 am)

Change RULES_VERSION every time you change a threshold, and write the change
in the project notebook.
"""

RULES_VERSION = "v0 (placeholders, Dec 2026)"


def station_rule(x):
    """Method 1: uses ONLY the station's own measurements."""
    # TODO (Varun): write this rule
    return "clear"


def model_rule(x):
    """Method 2: uses ONLY the weather model (Open-Meteo)."""
    # TODO (Varun): write this rule
    return "clear"


def combined_rule(x):
    """Method 3: uses both the station and the model."""
    # TODO (Varun): write this rule
    return "clear"