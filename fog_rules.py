"""
fog_rules.py - Varun's three fog forecast rules.

Each rule gets a dictionary called `x` with the inputs saved by
nightly_forecast.py, and must return exactly one word: "fog", "mist" or "clear".
A missing value is None, so check for None before comparing.

Inputs you can use (temperatures in F, wind in mph, pressure in hPa):
  Station (calibrated):  x["temp_cal_f"], 
                         x["hum_cal_pct"], 
                         x["dewpoint_cal_f"],
                         x["gap_cal_f"]            (temperature minus dew point now)
                         x["gap_change_3h_f"]      (negative = gap closing)
                         x["press_change_3h_hpa"], 
                         x["wind_mph"], 
                         x["wind_max_6h_mph"]
                         x["hours_saturated_6h"]
                         x["temp_drop_6h_f"]
                         x["dewpoint_change_6h_f"]
                         x["wind_max_1h_mph"],
                         x["press_change_24h_hpa"]
                         x["wind_dir_deg"], 
                         x["station_stale"] (True if data is old)
  Weather model:         
                         x["model_low_f"]          (forecast low before 10 am)
                         x["model_low_minus_station_dew_f"]
                         x["model_min_gap_window_f"]  (smallest temp - dew point, 7-10 am)
                         x["model_wind_window_mph"], 
                         x["model_wind_dir_window_deg"],
                         x["model_low_cloud_window_pct"], 
                         x["model_min_visibility_window_km"]
  Timing:                x["lead_hours"]           (hours before 7 am)

Change RULES_VERSION every time you change a threshold, and write the change
in the project notebook.
"""

RULES_VERSION = "v5 station / v1 model / v1 combined (Dec 21)"

#Rule 1 written by Varun; AI tested it on logged mornings and suggested checks.
def station_rule(x):
    gap_change = x["gap_change_3h_f"]
    gap = x["gap_cal_f"]
    wind = x["wind_mph"]
    press_change = x["press_change_3h_hpa"]
    hrs_saturated = x["hours_saturated_6h"] 
    if gap is None:
        return "clear"
    # Fog: air saturated (gap <= 1), calm-ish (wind <= 4), pressure steady or rising,
    # and saturated for at least 3 of the last 6 hours
    if gap <= 1 and wind is not None and wind <= 4 and press_change is not None and press_change >= 0 and hrs_saturated is not None and hrs_saturated >= 3:
        return "fog"
    # Mist: air saturated for at least 1 of the last 6 hours, and the gap is small (<= 2.5)
    # or closing fast (dropped 2 F or more in 3 hours)
    elif hrs_saturated is not None and hrs_saturated >= 1 and (gap <= 2.5 or (gap_change is not None and gap_change <= -2.0)):
        return "mist"
    return "clear"
    


def model_rule(x):
    vis   = x["model_min_visibility_window_km"]
    gap   = x["model_min_gap_window_f"]
    wind  = x["model_wind_window_mph"]
    cloud = x["model_low_cloud_window_pct"]

    if gap is None:                    # no model data -> play safe
        return "clear"

    # FOG: the model expects very low visibility, OR saturated and calm
    if (vis is not None and vis <= 1) or (gap <= 1 and wind is not None and wind <= 5.0):
        return "fog"

    # MIST: lower visibility, OR nearly saturated with lots of low cloud
    elif (vis is not None and vis < 5) or (gap <= 2.5 and cloud is not None and cloud >= 80):
        return "mist"

    return "clear"


def combined_rule(x):
    # --- read inputs ---
    gap       = x["gap_cal_f"]
    hrs_sat   = x["hours_saturated_6h"]
    m_gap     = x["model_min_gap_window_f"]
    m_cloud   = x["model_low_cloud_window_pct"]
    m_vis     = x["model_min_visibility_window_km"]
    low_vs_dew = x["model_low_minus_station_dew_f"]

    if gap is None or m_gap is None:
        return "clear"

    # --- station signal: is OUR air saturated? ---
    station_wet = (hrs_sat is not None and hrs_sat >= 3) and gap <= 1

    # --- model signal: does the MODEL expect moist, cloudy air in the morning? ---
    model_wet = m_gap <= 1 or (m_cloud is not None and m_cloud >= 80)

    # --- strong signal: the model expects very low visibility ---
    model_fog = m_vis is not None and m_vis <= 1

    # --- combine ---
    if model_fog or (station_wet and model_wet and low_vs_dew is not None and low_vs_dew <= 2):
        return "fog"
    elif station_wet and model_wet:
        return "mist"
    elif model_wet and (low_vs_dew is not None and low_vs_dew <= 4):
        return "mist"        # model says moist air and ours should cool to it
    return "clear"