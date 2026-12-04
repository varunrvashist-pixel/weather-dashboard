import base64
from datetime import datetime
import json
import os
from zoneinfo import ZoneInfo
from google.oauth2.service_account import Credentials
import gspread
import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import requests
import streamlit as st

st.set_page_config(
    page_title="Weather Station Command Center",
    page_icon="🌦️",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# ---------------- THEME & GLASSMORPHIC STYLING ----------------
st.markdown(
    """
<style>
    /* Dark background canvas */
    .stApp {
        background-color: #0d1117;
        color: #e6edf3;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    }

    /* Elevated Glass Cards */
    div[data-testid="stVerticalBlockBorderWrapper"] {
        background: rgba(22, 27, 34, 0.75) !important;
        border: 1px solid rgba(240, 246, 252, 0.1) !important;
        border-radius: 14px !important;
        padding: 1.15rem !important;
        backdrop-filter: blur(12px) !important;
        -webkit-backdrop-filter: blur(12px) !important;
        box-shadow: 0 8px 24px rgba(1, 4, 9, 0.4) !important;
        margin-bottom: 0.85rem !important;
    }

    /* Metric Card Typography */
    div[data-testid="stMetricValue"] {
        font-size: 1.85rem !important;
        font-weight: 700 !important;
        color: #f0f6fc !important;
        letter-spacing: -0.02em !important;
    }
    div[data-testid="stMetricLabel"] {
        color: #8b949e !important;
        font-size: 0.82rem !important;
        text-transform: uppercase !important;
        letter-spacing: 0.06em !important;
        font-weight: 600 !important;
    }

    /* Compact Divider */
    hr {
        margin: 1.5rem 0 !important;
        border-color: rgba(240, 246, 252, 0.08) !important;
    }
    
    /* Top Navigation Button Styling */
    div.stButton > button {
        border-radius: 8px !important;
        border: 1px solid rgba(240, 246, 252, 0.2) !important;
        background-color: rgba(22, 27, 34, 0.8) !important;
        color: #e6edf3 !important;
        font-weight: 600 !important;
        padding: 0.5rem 0.75rem !important;
        font-size: 0.88rem !important;
        transition: all 0.2s ease-in-out;
    }
    div.stButton > button:hover {
        border-color: #ff4b4b !important;
        color: #ff4b4b !important;
    }

    /* Active / Selected Tab Style (Red) */
    div.stButton > button[kind="primary"] {
        background-color: #da3633 !important;
        border-color: #f85149 !important;
        color: #ffffff !important;
        box-shadow: 0 0 10px rgba(218, 54, 51, 0.4) !important;
    }
</style>
""",
    unsafe_allow_html=True,
)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

LACROSSE_SHEET_ID = "1NwM9U45ulkX_bTh5OVW5Sucah5VkacV7G1dj9uYXDXw"
TEMPEST_SHEET_ID = "1krSreOTSO_JkXZy_aVzsMKtOgQNUombxadCT6JqUCjQ"
DIY_SHEET_ID = "1YdRqfRsdRBIKEtmVNGujmUIpSGTWbYyVejcGfbVcQbI"
METAR_SHEET_ID = "1ZMwL4PO-vWTFPPk829Z6NCm5853zbh_ykmMn6mhBZaQ"


# ---------------- MICROCLIMATE, DEW POINT & FOG HELPERS ----------------
def clean_float(val):
  if val is None or pd.isna(val):
    return None
  try:
    c = (
        str(val)
        .replace("°F", "")
        .replace("F", "")
        .replace("°", "")
        .replace("%", "")
        .replace("hPa", "")
        .replace("mph", "")
        .replace("in", "")
        .strip()
    )
    return float(c) if c else None
  except Exception:
    return None


def compute_dew_point(temp_raw, hum_raw):
  try:
    tf = clean_float(temp_raw)
    rh = clean_float(hum_raw)
    if tf is None or rh is None or rh <= 0 or rh > 100:
      return None

    tc = (tf - 32.0) * 5.0 / 9.0
    a, b = 17.27, 237.7
    alpha = ((a * tc) / (b + tc)) + np.log(rh / 100.0)
    dew_c = (b * alpha) / (a - alpha)
    return round((dew_c * 9.0 / 5.0) + 32.0, 1)
  except Exception:
    return None


def compute_relative_humidity(temp_c, dewp_c):
  """Calculates Relative Humidity (%) from Celsius temp and dew point via Magnus formula."""
  try:
    if temp_c is None or dewp_c is None:
      return None
    a, b = 17.27, 237.7
    rh = 100.0 * (
        np.exp((a * dewp_c) / (b + dewp_c))
        / np.exp((a * temp_c) / (b + temp_c))
    )
    return round(float(np.clip(rh, 0.0, 100.0)), 1)
  except Exception:
    return None


def compute_diy_fog_index(df_diy, prox_span=120.0):
  """Computes a pure thermodynamic 0.0 (Clear) to 1.0 (Dense Fog) index from BME280 Temp & Humidity."""
  if df_diy.empty:
    return df_diy

  diy_out = df_diy.copy()

  temp_col = find_col(diy_out, ["Temperature", "Temp", "Temp (F)", "temp_f"])
  hum_col = find_col(
      diy_out, ["Humidity (%)", "Humidity", "Relative Humidity", "hum"]
  )

  thermo_score = pd.Series(0.0, index=diy_out.index)
  if temp_col and hum_col:
    tf = pd.to_numeric(
        diy_out[temp_col].astype(str).str.replace(r"[^\d.-]", "", regex=True),
        errors="coerce",
    )
    rh = pd.to_numeric(
        diy_out[hum_col].astype(str).str.replace(r"[^\d.-]", "", regex=True),
        errors="coerce",
    )

    tc = (tf - 32.0) * 5.0 / 9.0
    rh_safe = rh.clip(1.0, 100.0)
    alpha = ((17.27 * tc) / (237.7 + tc)) + np.log(rh_safe / 100.0)
    dew_f = ((237.7 * alpha) / (17.27 - alpha)) * 9.0 / 5.0 + 32.0
    spread_f = (tf - dew_f).clip(lower=0.0)

    spread_factor = ((4.5 - spread_f) / 4.5).clip(0.0, 1.0)
    rh_factor = ((rh - 82.0) / 17.0).clip(0.0, 1.0)
    thermo_score = ((spread_factor**0.75) * (rh_factor**0.85)).fillna(0.0)

  diy_out["Fog Index"] = thermo_score.clip(0.0, 1.0).round(2)
  return diy_out


def normalize_fog_signals(df_diy, df_metar=None, prox_span=120.0):
  """Maps both DIY BME280 and METAR onto the same 0.0 (Clear) to 1.0 (Dense Fog) scale."""
  diy_out = compute_diy_fog_index(df_diy, prox_span=prox_span)
  metar_out = df_metar.copy() if df_metar is not None else pd.DataFrame()

  if not metar_out.empty:
    fog_col = find_col(metar_out, ["Fog", "Fog Index"])
    vis_col = find_col(metar_out, ["Visibility", "visib"])

    fog_series = (
        pd.to_numeric(metar_out[fog_col], errors="coerce")
        if fog_col
        else pd.Series(np.nan, index=metar_out.index)
    )

    if vis_col:
      vis = pd.to_numeric(metar_out[vis_col], errors="coerce").clip(0.0, 10.0)
      vis_derived = (1.0 - (vis / 10.0)).round(2)
      fog_series = fog_series.fillna(vis_derived)

    metar_out["Fog Index"] = fog_series.fillna(0.0).clip(0.0, 1.0).round(2)

  return diy_out, metar_out


def classify_fog_label(val):
  """Maps a 0.0-1.0 Fog Index to 6 human-readable hover levels."""
  if val is None or pd.isna(val):
    return "N/A"
  if val < 0.10:
    return f"Clear ({val:.2f})"
  elif val < 0.25:
    return f"Trace Mist ({val:.2f})"
  elif val < 0.45:
    return f"Light Fog ({val:.2f})"
  elif val < 0.65:
    return f"Moderate Fog ({val:.2f})"
  elif val < 0.85:
    return f"Thick Fog ({val:.2f})"
  else:
    return f"Dense Fog ({val:.2f})"


def get_live_badge(latest_ts, max_live_mins=10):
  if pd.isna(latest_ts):
    return '<span style="color:#8b949e; font-size:0.75rem; font-weight:600;">⚪ OFFLINE</span>'

  now = datetime.now(ZoneInfo("America/Los_Angeles")).replace(tzinfo=None)
  raw_time = pd.to_datetime(latest_ts).replace(tzinfo=None)

  diff_min = max(0, int((now - raw_time).total_seconds() / 60))
  if diff_min <= max_live_mins:
    return '<span style="background:rgba(46,160,67,0.15); color:#3fb950; border:1px solid rgba(46,160,67,0.4); padding:2px 8px; border-radius:12px; font-size:0.72rem; font-weight:600;">🟢 LIVE</span>'
  elif diff_min <= 90:
    return f'<span style="background:rgba(210,153,34,0.15); color:#d29922; border:1px solid rgba(210,153,34,0.4); padding:2px 8px; border-radius:12px; font-size:0.72rem; font-weight:600;">🟡 {diff_min}m AGO</span>'
  else:
    hrs = diff_min // 60
    return f'<span style="background:rgba(248,81,73,0.15); color:#f85149; border:1px solid rgba(248,81,73,0.4); padding:2px 8px; border-radius:12px; font-size:0.72rem; font-weight:600;">🔴 {hrs}h AGO</span>'


def get_fog_badge(risk):
  if risk == "High":
    return '<span style="background:rgba(248,81,73,0.18); color:#ff7b72; border:1px solid rgba(248,81,73,0.45); padding:4px 12px; border-radius:16px; font-weight:700; font-size:0.85rem; letter-spacing:0.04em;">⚠️ HIGH RISK</span>'
  elif risk == "Moderate":
    return '<span style="background:rgba(210,153,34,0.18); color:#e3b341; border:1px solid rgba(210,153,34,0.45); padding:4px 12px; border-radius:16px; font-weight:700; font-size:0.85rem; letter-spacing:0.04em;">⚡ MODERATE</span>'
  elif risk == "Low":
    return '<span style="background:rgba(46,160,67,0.18); color:#56d364; border:1px solid rgba(46,160,67,0.45); padding:4px 12px; border-radius:16px; font-weight:700; font-size:0.85rem; letter-spacing:0.04em;">✓ LOW / CLEAR</span>'
  return '<span style="color:#8b949e; font-size:0.85rem;">N/A</span>'


def detect_pacific_high_pressure(df_history):
  if df_history.empty:
    return {"status": "Neutral"}

  press_col = find_col(
      df_history, ["Pressure", "Pressure (hPa)", "Barometric Pressure", "press"]
  )
  trend = 0.0

  if press_col and not df_history.empty:
    numeric_p = pd.to_numeric(
        df_history[press_col]
        .astype(str)
        .str.replace("hPa", "", regex=False)
        .str.strip(),
        errors="coerce",
    ).dropna()
    if len(numeric_p) >= 2:
      curr = numeric_p.iloc[-1]
      baseline_idx = max(0, len(numeric_p) - 60)
      prev = numeric_p.iloc[baseline_idx]
      trend = round(float(curr - prev), 1)

      if curr >= 1018.0 and trend >= 0.0:
        return {"status": "Strong High (Inversion Lid)"}
      elif curr >= 1014.0 and trend >= -0.5:
        return {"status": "Moderate High"}
  return {"status": "Neutral"}


# ---------------- GOOGLE SHEETS & METAR INGESTION ----------------
def get_google_sheets_client():
  if os.path.exists("cloud_key.json"):
    creds = Credentials.from_service_account_file("cloud_key.json", scopes=SCOPES)
    return gspread.authorize(creds)

  try:
    if "GCP_KEY_BASE64" in st.secrets:
      key_json = base64.b64decode(st.secrets["GCP_KEY_BASE64"]).decode("utf-8")
      creds_info = json.loads(key_json)
      creds = Credentials.from_service_account_info(creds_info, scopes=SCOPES)
      return gspread.authorize(creds)
  except Exception:
    pass

  st.error("Missing GCP credentials.")
  st.stop()


def find_col(df, options):
  for opt in options:
    for c in df.columns:
      if opt.lower() == str(c).strip().lower():
        return c
  return None


@st.cache_data(ttl=180)
def load_sheet_data(sheet_id):
  if not sheet_id:
    return pd.DataFrame()
  try:
    gc = get_google_sheets_client()
    sheet = gc.open_by_key(sheet_id).sheet1
    records = sheet.get_all_records()
    if not records:
      return pd.DataFrame()
    df = pd.DataFrame(records)

    time_col = find_col(
        df, ["Date/Time", "Timestamp", "Date", "Time", "Datetime", "Logged At"]
    )
    if time_col:
      df["Timestamp"] = pd.to_datetime(df[time_col], errors="coerce")
      df = df.dropna(subset=["Timestamp"])
      return df.sort_values("Timestamp")
    else:
      return pd.DataFrame()
  except Exception as e:
    st.error(f"Error loading sheet: {e}")
    return pd.DataFrame()


@st.cache_data(ttl=300)
def fetch_live_metar_banner(icao="KSQL"):
  """Fetches the latest raw METAR string & flight category for the live banner."""
  try:
    url = f"https://aviationweather.gov/api/data/metar?ids={icao}&format=json"
    resp = requests.get(url, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    if not data:
      return None
    obs = data[0]
    return {
        "flt_cat": obs.get("fltCat", "N/A"),
        "raw_ob": obs.get("rawOb", "N/A"),
    }
  except Exception:
    return None


def format_display_time(ts):
  if pd.isna(ts):
    return "N/A"
  return pd.to_datetime(ts).strftime("%b %d, %-I:%M:%S %p")


def filter_by_duration(df, duration):
  if df.empty or "Timestamp" not in df.columns:
    return df.copy()

  temp_df = df.copy()
  latest_time = temp_df["Timestamp"].max()

  if duration == "daily":
    start_of_day = latest_time.normalize()
    end_of_day = start_of_day + pd.Timedelta(days=1)
    return temp_df[
        (temp_df["Timestamp"] >= start_of_day)
        & (temp_df["Timestamp"] < end_of_day)
    ].copy()
  elif duration == "weekly":
    cutoff = latest_time - pd.Timedelta(days=7)
  elif duration == "monthly":
    cutoff = latest_time - pd.Timedelta(days=30)
  elif duration == "all":
    return temp_df
  else:
    return temp_df

  return temp_df[temp_df["Timestamp"] >= cutoff].copy()


def add_daily_cumulative_rain(df, is_cumulative_counter=False):
  """Computes running daily rainfall total (inches) per calendar day."""
  if df.empty or "Timestamp" not in df.columns:
    return df.copy()

  out = df.sort_values("Timestamp").copy()
  rain_col = find_col(out, ["Rain", "Rainfall", "Precipitation", "Rain (in)"])
  if not rain_col:
    return out

  rain_vals = (
      pd.to_numeric(
          out[rain_col].astype(str).str.replace(r"[^\d.-]", "", regex=True),
          errors="coerce",
      )
      .fillna(0.0)
      .clip(lower=0.0)
  )

  day_key = out["Timestamp"].dt.date

  if is_cumulative_counter:
    day_start_val = rain_vals.groupby(day_key).transform("first")
    out["Daily Rain"] = (rain_vals - day_start_val).clip(lower=0.0).round(3)
  else:
    out["Daily Rain"] = rain_vals.groupby(day_key).cumsum().round(3)

  return out


def extract_station_metrics(df):
  """Extracts core current metrics without falling back to wrong columns."""
  if df.empty:
    return None

  latest = df.iloc[-1]

  t_col = find_col(
      df,
      [
          "Temperature",
          "Temp",
          "Temp (F)",
          "temp_f",
          "Outdoor Temp",
          "Air Temp",
          "air_temperature",
      ],
  )
  h_col = find_col(
      df,
      [
          "Humidity (%)",
          "Humidity",
          "Relative Humidity",
          "hum",
          "Outdoor Humidity",
          "relative_humidity",
      ],
  )
  w_col = find_col(
      df,
      [
          "Wind Speed (mph)",
          "Wind Speed",
          "Wind",
          "Wind_Speed",
          "wind_mph",
          "Wind (mph)",
          "wind_avg",
          "WindSpeed",
      ],
  )
  r_col = find_col(
      df, ["Daily Rain", "Rain", "Rainfall", "Precipitation", "Rain (in)"]
  )
  p_col = find_col(
      df, ["Pressure", "Pressure (hPa)", "Barometric Pressure", "press"]
  )
  v_col = find_col(df, ["Visibility", "visib"])
  f_col = find_col(df, ["Fog Index", "Fog"])
  c_col = find_col(df, ["Conditions", "wxString"])

  val_t = clean_float(latest[t_col]) if t_col else None
  val_h = clean_float(latest[h_col]) if h_col else None
  val_w = clean_float(latest[w_col]) if w_col else None
  val_r = clean_float(latest[r_col]) if r_col else None
  val_p = clean_float(latest[p_col]) if p_col else None
  val_v = clean_float(latest[v_col]) if v_col else None
  val_f = clean_float(latest[f_col]) if f_col else None
  val_c = (
      str(latest[c_col]).strip()
      if c_col and pd.notna(latest[c_col]) and str(latest[c_col]).strip()
      else None
  )

  return {
      "temp_str": f"{val_t} °F" if val_t is not None else "N/A",
      "hum_str": f"{val_h} %" if val_h is not None else "N/A",
      "wind_str": f"{val_w} mph" if val_w is not None else "TBD",
      "rain_str": f"{val_r:.2f} in" if val_r is not None else "0.00 in",
      "press_str": f"{val_p} hPa" if val_p is not None else "N/A",
      "vis_str": f"{val_v} mi" if val_v is not None else "N/A",
      "fog_val": val_f,
      "cond_str": val_c,
      "raw_ts": latest["Timestamp"],
      "time_str": format_display_time(latest["Timestamp"]),
  }


# ---------------- DYNAMIC HORIZON FORECAST ENGINE (BME280 DRIVEN) ----------------
def analog_forecast(df, hours_ahead=2):
  min_records = 30 if hours_ahead < 24 else 60
  if len(df) < min_records:
    return (
        None,
        f"Requires more logged BME280 observations to project +{hours_ahead}"
        " hours.",
    )

  df_clean = df.sort_values("Timestamp").copy()
  current = df_clean.iloc[-1]
  curr_time = current["Timestamp"]

  t_col = find_col(df_clean, ["Temperature", "Temp", "Temp (F)", "temp_f"])
  h_col = find_col(df_clean, ["Humidity (%)", "Humidity", "Relative Humidity"])
  w_col = find_col(
      df_clean, ["Wind Speed (mph)", "Wind Speed", "Wind", "wind_mph"]
  )
  r_col = find_col(df_clean, ["Rain", "Rainfall", "Precipitation"])

  curr_t = clean_float(current[t_col] if t_col else None)
  curr_h = clean_float(current[h_col] if h_col else None)

  if curr_t is None or curr_h is None:
    return None, "Current BME280 temperature or humidity could not be parsed."

  min_past_hours = max(12, hours_ahead + 2)
  past_df = df_clean[
      df_clean["Timestamp"] < (curr_time - pd.Timedelta(hours=min_past_hours))
  ].copy()

  target_hour = curr_time.hour
  past_df["hour_diff"] = (past_df["Timestamp"].dt.hour - target_hour).abs()
  candidates = past_df[
      (past_df["hour_diff"] <= 1) | (past_df["hour_diff"] >= 23)
  ].copy()

  if len(candidates) < 2:
    return None, f"Not enough matching historical hours for +{hours_ahead}h."

  candidates["num_t"] = candidates[t_col].apply(clean_float)
  candidates["num_h"] = candidates[h_col].apply(clean_float)
  candidates = candidates.dropna(subset=["num_t", "num_h"])

  if candidates.empty:
    return None, "Historical records lack usable numeric observations."

  candidates["diff"] = np.sqrt(
      (candidates["num_t"] - curr_t) ** 2 + (candidates["num_h"] - curr_h) ** 2
  )
  best_matches = candidates.nsmallest(5, "diff")

  future_temps, future_hums, future_rains = [], [], []
  window_margin = (
      pd.Timedelta(minutes=30) if hours_ahead < 24 else pd.Timedelta(hours=1)
  )

  for _, match_row in best_matches.iterrows():
    match_time = match_row["Timestamp"]
    target_future = match_time + pd.Timedelta(hours=hours_ahead)

    future_window = df_clean[
        (df_clean["Timestamp"] >= target_future - window_margin)
        & (df_clean["Timestamp"] <= target_future + window_margin)
    ]
    if not future_window.empty:
      val_t = clean_float(future_window.iloc[0].get(t_col))
      val_h = clean_float(future_window.iloc[0].get(h_col))
      if val_t is not None:
        future_temps.append(val_t)
      if val_h is not None:
        future_hums.append(val_h)

      if r_col:
        val_r = clean_float(future_window.iloc[0].get(r_col))
        if val_r is not None:
          future_rains.append(val_r)

  pred_wind_str = "TBD"
  if w_col:
    best_match_time = best_matches.iloc[0]["Timestamp"]
    end_time = best_match_time + pd.Timedelta(hours=hours_ahead)

    continuous_wind_window = df_clean[
        (df_clean["Timestamp"] >= best_match_time)
        & (df_clean["Timestamp"] <= end_time)
    ]

    if not continuous_wind_window.empty:
      wind_series = continuous_wind_window[w_col].apply(clean_float).dropna()
      if not wind_series.empty:
        avg_wind = wind_series.mean()
        gusts = wind_series[wind_series > avg_wind]

        if gusts.empty:
          pred_wind_str = f"{round(avg_wind, 1)} mph"
        else:
          pred_wind_str = (
              f"{round(gusts.min(), 1)} - {round(gusts.max(), 1)} mph"
          )

  if not future_temps:
    return (
        None,
        f"Found matches, but subsequent +{hours_ahead}h records were not"
        " logged.",
    )

  pred_t = round(float(np.mean(future_temps)), 1)
  pred_h = round(float(np.mean(future_hums)), 1)
  pred_dew = compute_dew_point(pred_t, pred_h)

  pred_r = round(float(np.mean(future_rains)), 2) if future_rains else 0.0
  delta_t = round(pred_t - curr_t, 1)

  pred_spread = pred_t - pred_dew if pred_dew is not None else 99.0
  if pred_h >= 88 or pred_spread <= 2.5:
    fog_flag = "High"
  elif pred_h >= 80 or pred_spread <= 4.0:
    fog_flag = "Moderate"
  else:
    fog_flag = "Low"

  high_p_info = detect_pacific_high_pressure(df_clean)
  if (
      high_p_info["status"] == "Strong High (Inversion Lid)"
      and fog_flag == "Moderate"
  ):
    fog_flag = "High"

  return {
      "pred_temp": pred_t,
      "pred_wind": pred_wind_str,
      "pred_rain": pred_r,
      "delta_temp": delta_t,
      "fog_risk": fog_flag,
      "matches": len(future_temps),
      "closest_date": best_matches.iloc[0]["Timestamp"].strftime("%b %d, %Y"),
  }, None


# ---------------- SINGLE-STATION CHARTS ----------------
def render_styled_chart(
    clean_df,
    col_name,
    title,
    color_hex,
    fill_rgba,
    tick_format,
    day_x_range,
    y_range=None,
):
  show_markers = len(clean_df) <= 15
  fig = px.line(
      clean_df,
      x="Timestamp",
      y=col_name,
      title=title,
      markers=show_markers,
  )
  fig.update_traces(
      line=dict(color=color_hex, width=2.5),
      marker=dict(size=7, color=color_hex),
      fill="tozeroy",
      fillcolor=fill_rgba,
      hovertemplate="%{x|%b %d, %-I:%M %p}<br><b>%{y}</b><extra></extra>",
  )
  yaxis_dict = dict(
      showgrid=True,
      gridcolor="rgba(240,246,252,0.06)",
      color="#8b949e",
      zeroline=False,
  )
  if y_range:
    yaxis_dict["range"] = y_range

  layout_args = dict(
      paper_bgcolor="rgba(0,0,0,0)",
      plot_bgcolor="rgba(0,0,0,0)",
      font=dict(color="#8b949e", family="-apple-system, sans-serif"),
      hovermode="x unified",
      margin=dict(l=10, r=10, t=35, b=10),
      xaxis=dict(
          showgrid=False,
          tickformat=tick_format,
          color="#8b949e",
          linecolor="rgba(240,246,252,0.1)",
      ),
      yaxis=yaxis_dict,
  )
  if day_x_range:
    layout_args["xaxis_range"] = day_x_range
  fig.update_layout(**layout_args)
  return fig


def render_station_charts(
    df,
    tab_name,
    include_wind=False,
    include_rain=True,
    custom_press_range=None,
):
  if df.empty:
    st.info("No logged data available in this timeframe.")
    return

  plot_df = df.copy()
  day_x_range = None
  tick_format = "%b %d, %-I:%M %p"

  if tab_name == "daily" and not plot_df.empty:
    day_start = plot_df["Timestamp"].max().normalize()
    day_end = day_start + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    day_x_range = [day_start, day_end]
    tick_format = "%-I:%M %p"

  temp_col = find_col(plot_df, ["Temperature", "Temp", "Temp (F)", "temp_f"])
  hum_col = find_col(plot_df, ["Humidity (%)", "Humidity", "Relative Humidity"])
  wind_col = find_col(
      plot_df, ["Wind Speed (mph)", "Wind Speed", "Wind", "wind_mph"]
  )
  rain_col = find_col(
      plot_df, ["Daily Rain", "Rain", "Rainfall", "Precipitation"]
  )
  press_col = find_col(
      plot_df, ["Pressure", "Pressure (hPa)", "Barometric Pressure"]
  )
  vis_col = find_col(plot_df, ["Visibility", "visib"])
  fog_col = find_col(plot_df, ["Fog Index", "Fog"])

  chart_config = {"responsive": True, "displayModeBar": False}

  if temp_col:
    plot_df[temp_col] = pd.to_numeric(
        plot_df[temp_col]
        .astype(str)
        .str.replace("°F", "", regex=False)
        .str.strip(),
        errors="coerce",
    )
    clean_temp = plot_df.dropna(subset=[temp_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_temp.empty:
      st.plotly_chart(
          render_styled_chart(
              clean_temp,
              temp_col,
              "Temperature Trend",
              "#f97316",
              "rgba(249, 115, 22, 0.08)",
              tick_format,
              day_x_range,
          ),
          use_container_width=True,
          config=chart_config,
      )

  if hum_col:
    plot_df[hum_col] = pd.to_numeric(
        plot_df[hum_col]
        .astype(str)
        .str.replace("%", "", regex=False)
        .str.strip(),
        errors="coerce",
    )
    clean_hum = plot_df.dropna(subset=[hum_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_hum.empty:
      st.plotly_chart(
          render_styled_chart(
              clean_hum,
              hum_col,
              "Relative Humidity Trend",
              "#3b82f6",
              "rgba(59, 130, 246, 0.08)",
              tick_format,
              day_x_range,
          ),
          use_container_width=True,
          config=chart_config,
      )

  if include_wind and wind_col:
    plot_df[wind_col] = pd.to_numeric(
        plot_df[wind_col]
        .astype(str)
        .str.replace("mph", "", regex=False)
        .str.strip(),
        errors="coerce",
    )
    clean_wind = plot_df.dropna(subset=[wind_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_wind.empty:
      st.plotly_chart(
          render_styled_chart(
              clean_wind,
              wind_col,
              "Wind Speed Trend",
              "#06b6d4",
              "rgba(6, 182, 212, 0.08)",
              tick_format,
              day_x_range,
          ),
          use_container_width=True,
          config=chart_config,
      )

  if include_rain and rain_col:
    plot_df[rain_col] = pd.to_numeric(
        plot_df[rain_col]
        .astype(str)
        .str.replace("in", "", regex=False)
        .str.strip(),
        errors="coerce",
    )
    clean_rain = plot_df.dropna(subset=[rain_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_rain.empty:
      st.plotly_chart(
          render_styled_chart(
              clean_rain,
              rain_col,
              "Daily Cumulative Rainfall (in)",
              "#60a5fa",
              "rgba(96, 165, 250, 0.08)",
              tick_format,
              day_x_range,
          ),
          use_container_width=True,
          config=chart_config,
      )

  if press_col:
    plot_df[press_col] = pd.to_numeric(
        plot_df[press_col]
        .astype(str)
        .str.replace("hPa", "", regex=False)
        .str.strip(),
        errors="coerce",
    )
    clean_press = plot_df.dropna(subset=[press_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_press.empty:
      st.plotly_chart(
          render_styled_chart(
              clean_press,
              press_col,
              "Barometric Pressure Trend",
              "#a855f7",
              "rgba(168, 85, 247, 0.08)",
              tick_format,
              day_x_range,
              y_range=custom_press_range,
          ),
          use_container_width=True,
          config=chart_config,
      )

  if vis_col:
    plot_df[vis_col] = pd.to_numeric(plot_df[vis_col], errors="coerce")
    clean_vis = plot_df.dropna(subset=[vis_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_vis.empty:
      st.plotly_chart(
          render_styled_chart(
              clean_vis,
              vis_col,
              "Visibility Trend (Miles)",
              "#10b981",
              "rgba(16, 185, 129, 0.08)",
              tick_format,
              day_x_range,
              y_range=[-0.5, 10.5],
          ),
          use_container_width=True,
          config=chart_config,
      )

  if fog_col:
    plot_df[fog_col] = pd.to_numeric(plot_df[fog_col], errors="coerce")
    clean_fog = plot_df.dropna(subset=[fog_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_fog.empty:
      clean_fog["Fog_Label"] = clean_fog[fog_col].apply(classify_fog_label)
      show_markers = len(clean_fog) <= 15
      fig_fog = px.line(
          clean_fog,
          x="Timestamp",
          y=fog_col,
          title="Normalized Fog Index (0 = Clear, 1 = Dense Fog)",
          markers=show_markers,
          custom_data=["Fog_Label"],
      )
      fig_fog.update_traces(
          line=dict(color="#f43f5e", width=2.5),
          marker=dict(size=7, color="#f43f5e"),
          fill="tozeroy",
          fillcolor="rgba(244, 63, 94, 0.08)",
          hovertemplate="%{x|%b %d, %-I:%M %p}<br><b>%{customdata[0]}</b><extra></extra>",
      )
      layout_fog = dict(
          paper_bgcolor="rgba(0,0,0,0)",
          plot_bgcolor="rgba(0,0,0,0)",
          font=dict(color="#8b949e", family="-apple-system, sans-serif"),
          hovermode="x unified",
          margin=dict(l=10, r=10, t=35, b=10),
          xaxis=dict(
              showgrid=False,
              tickformat=tick_format,
              color="#8b949e",
              linecolor="rgba(240,246,252,0.1)",
          ),
          yaxis=dict(
              showgrid=True,
              gridcolor="rgba(240,246,252,0.06)",
              color="#8b949e",
              zeroline=False,
              range=[-0.05, 1.05],
          ),
      )
      if day_x_range:
        layout_fog["xaxis_range"] = day_x_range
      fig_fog.update_layout(**layout_fog)
      st.plotly_chart(fig_fog, use_container_width=True, config=chart_config)


# ---------------- COMBINED MULTI-LINE CHARTS (SHARED METRICS ONLY) ----------------
def render_combined_chart(
    df_dict,
    col_options,
    title,
    y_suffix,
    tick_format,
    day_x_range,
    y_range=None,
):
  """Plots a comparison chart ONLY when BOTH DIY BME280 and the selected station have valid data."""
  fig = go.Figure()
  colors = {
      "Tempest": "#06b6d4",
      "METAR (KSQL)": "#10b981",
      "DIY BME280": "#f97316",
  }
  valid_stations = 0

  for station_name, df in df_dict.items():
    if df.empty:
      continue
    col = find_col(df, col_options)
    if col:
      plot_df = df.copy()
      plot_df[col] = (
          plot_df[col].astype(str).str.replace(r"[^\d.-]", "", regex=True)
      )
      plot_df[col] = pd.to_numeric(plot_df[col], errors="coerce")
      clean_df = plot_df.dropna(subset=[col, "Timestamp"]).sort_values(
          "Timestamp"
      )

      if not clean_df.empty:
        valid_stations += 1
        trace_mode = "lines+markers" if len(clean_df) <= 15 else "lines"

        if "Fog" in title:
          custom_labels = clean_df[col].apply(classify_fog_label)
          hover_tmpl = (
              "%{x|%b %d, %-I:%M %p}<br><b>%{customdata}</b>"
              f"<extra>{station_name}</extra>"
          )
        else:
          custom_labels = None
          hover_tmpl = (
              f"%{{x|%b %d, %-I:%M %p}}<br><b>%{{y}} {y_suffix}</b>"
              f"<extra>{station_name}</extra>"
          )

        fig.add_trace(
            go.Scatter(
                x=clean_df["Timestamp"],
                y=clean_df[col],
                mode=trace_mode,
                name=station_name,
                customdata=custom_labels,
                line=dict(color=colors.get(station_name, "#ffffff"), width=2.5),
                marker=dict(size=7, color=colors.get(station_name, "#ffffff")),
                hovertemplate=hover_tmpl,
            )
        )

  if valid_stations < 2:
    return None

  yaxis_dict = dict(
      showgrid=True,
      gridcolor="rgba(240,246,252,0.06)",
      color="#8b949e",
      zeroline=False,
  )
  if y_range:
    yaxis_dict["range"] = y_range

  layout_args = dict(
      title=title,
      paper_bgcolor="rgba(0,0,0,0)",
      plot_bgcolor="rgba(0,0,0,0)",
      font=dict(color="#8b949e", family="-apple-system, sans-serif"),
      hovermode="x unified",
      margin=dict(l=10, r=10, t=35, b=10),
      xaxis=dict(
          showgrid=False,
          tickformat=tick_format,
          color="#8b949e",
          linecolor="rgba(240,246,252,0.1)",
      ),
      yaxis=yaxis_dict,
      legend=dict(
          orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1
      ),
  )
  if day_x_range:
    layout_args["xaxis_range"] = day_x_range

  fig.update_layout(**layout_args)
  return fig


# ---------------- MAIN APP NAVIGATION BUTTONS ----------------
if "current_page" not in st.session_state:
  st.session_state.current_page = "DIY_BME280"


def switch_tab(page_key):
  st.session_state.current_page = page_key


nav_cols = st.columns(5)

tabs = [
    ("🛠️ BME280", "DIY_BME280"),
    ("⚡ Tempest", "TEMPEST"),
    ("🏡 La Crosse", "LACROSSE"),
    ("✈️ METAR", "METAR"),
    ("📊 Station Comparison", "COMPARISON"),
]

for col, (label, page_key) in zip(nav_cols, tabs):
  with col:
    is_active = st.session_state.current_page == page_key
    st.button(
        label,
        key=f"nav_{page_key}",
        type="primary" if is_active else "secondary",
        use_container_width=True,
        on_click=switch_tab,
        args=(page_key,),
    )

st.markdown(
    "<hr style='margin-top: 0.5rem; margin-bottom: 1.5rem;'>",
    unsafe_allow_html=True,
)


# ---------------- RENDER SELECTED DASHBOARD ----------------
@st.fragment(run_every="180s")
def render_station_charts(
    df,
    tab_name,
    include_wind=False,
    include_rain=True,
    custom_press_range=None,
):
  if df.empty:
    st.info("No logged data available in this timeframe.")
    return

  plot_df = df.copy()
  day_x_range = None
  tick_format = "%b %d, %-I:%M %p"

  if tab_name == "daily" and not plot_df.empty:
    day_start = plot_df["Timestamp"].max().normalize()
    day_end = day_start + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    day_x_range = [day_start, day_end]
    tick_format = "%-I:%M %p"

  temp_col = find_col(plot_df, ["Temperature", "Temp", "Temp (F)", "temp_f"])
  hum_col = find_col(plot_df, ["Humidity (%)", "Humidity", "Relative Humidity"])
  wind_col = find_col(
      plot_df, ["Wind Speed (mph)", "Wind Speed", "Wind", "wind_mph"]
  )
  rain_col = find_col(
      plot_df, ["Daily Rain", "Rain", "Rainfall", "Precipitation"]
  )
  press_col = find_col(
      plot_df, ["Pressure", "Pressure (hPa)", "Barometric Pressure"]
  )
  vis_col = find_col(plot_df, ["Visibility", "visib"])
  fog_col = find_col(plot_df, ["Fog Index", "Fog"])

  chart_config = {"responsive": True, "displayModeBar": False}

  if temp_col:
    plot_df[temp_col] = pd.to_numeric(
        plot_df[temp_col]
        .astype(str)
        .str.replace("°F", "", regex=False)
        .str.strip(),
        errors="coerce",
    )
    clean_temp = plot_df.dropna(subset=[temp_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_temp.empty:
      st.plotly_chart(
          render_styled_chart(
              clean_temp,
              temp_col,
              "Temperature Trend",
              "#f97316",
              "rgba(249, 115, 22, 0.08)",
              tick_format,
              day_x_range,
          ),
          use_container_width=True,
          config=chart_config,
      )

  if hum_col:
    plot_df[hum_col] = pd.to_numeric(
        plot_df[hum_col]
        .astype(str)
        .str.replace("%", "", regex=False)
        .str.strip(),
        errors="coerce",
    )
    clean_hum = plot_df.dropna(subset=[hum_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_hum.empty:
      st.plotly_chart(
          render_styled_chart(
              clean_hum,
              hum_col,
              "Relative Humidity Trend",
              "#3b82f6",
              "rgba(59, 130, 246, 0.08)",
              tick_format,
              day_x_range,
          ),
          use_container_width=True,
          config=chart_config,
      )

  if include_wind and wind_col:
    plot_df[wind_col] = pd.to_numeric(
        plot_df[wind_col]
        .astype(str)
        .str.replace("mph", "", regex=False)
        .str.strip(),
        errors="coerce",
    )
    clean_wind = plot_df.dropna(subset=[wind_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_wind.empty:
      st.plotly_chart(
          render_styled_chart(
              clean_wind,
              wind_col,
              "Wind Speed Trend",
              "#06b6d4",
              "rgba(6, 182, 212, 0.08)",
              tick_format,
              day_x_range,
          ),
          use_container_width=True,
          config=chart_config,
      )

  if include_rain and rain_col:
    plot_df[rain_col] = pd.to_numeric(
        plot_df[rain_col]
        .astype(str)
        .str.replace("in", "", regex=False)
        .str.strip(),
        errors="coerce",
    )
    clean_rain = plot_df.dropna(subset=[rain_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_rain.empty:
      st.plotly_chart(
          render_styled_chart(
              clean_rain,
              rain_col,
              "Daily Cumulative Rainfall (in)",
              "#60a5fa",
              "rgba(96, 165, 250, 0.08)",
              tick_format,
              day_x_range,
          ),
          use_container_width=True,
          config=chart_config,
      )

  if press_col:
    plot_df[press_col] = pd.to_numeric(
        plot_df[press_col]
        .astype(str)
        .str.replace("hPa", "", regex=False)
        .str.strip(),
        errors="coerce",
    )
    clean_press = plot_df.dropna(subset=[press_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_press.empty:
      if custom_press_range:
        press_y_range = custom_press_range
      else:
        p_min = float(clean_press[press_col].min())
        p_max = float(clean_press[press_col].max())
        press_y_range = [round(p_min - 5.0, 1), round(p_max + 5.0, 1)]

      st.plotly_chart(
          render_styled_chart(
              clean_press,
              press_col,
              "Barometric Pressure Trend",
              "#a855f7",
              "rgba(168, 85, 247, 0.08)",
              tick_format,
              day_x_range,
              y_range=press_y_range,
          ),
          use_container_width=True,
          config=chart_config,
      )

  if vis_col:
    plot_df[vis_col] = pd.to_numeric(plot_df[vis_col], errors="coerce")
    clean_vis = plot_df.dropna(subset=[vis_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_vis.empty:
      st.plotly_chart(
          render_styled_chart(
              clean_vis,
              vis_col,
              "Visibility Trend (Miles)",
              "#10b981",
              "rgba(16, 185, 129, 0.08)",
              tick_format,
              day_x_range,
              y_range=[-0.5, 10.5],
          ),
          use_container_width=True,
          config=chart_config,
      )

  if fog_col:
    plot_df[fog_col] = pd.to_numeric(plot_df[fog_col], errors="coerce")
    clean_fog = plot_df.dropna(subset=[fog_col, "Timestamp"]).sort_values(
        "Timestamp"
    )
    if not clean_fog.empty:
      clean_fog["Fog_Label"] = clean_fog[fog_col].apply(classify_fog_label)
      show_markers = len(clean_fog) <= 15
      fig_fog = px.line(
          clean_fog,
          x="Timestamp",
          y=fog_col,
          title="Normalized Fog Index (0 = Clear, 1 = Dense Fog)",
          markers=show_markers,
          custom_data=["Fog_Label"],
      )
      fig_fog.update_traces(
          line=dict(color="#f43f5e", width=2.5),
          marker=dict(size=7, color="#f43f5e"),
          fill="tozeroy",
          fillcolor="rgba(244, 63, 94, 0.08)",
          hovertemplate="%{x|%b %d, %-I:%M %p}<br><b>%{customdata[0]}</b><extra></extra>",
      )
      layout_fog = dict(
          paper_bgcolor="rgba(0,0,0,0)",
          plot_bgcolor="rgba(0,0,0,0)",
          font=dict(color="#8b949e", family="-apple-system, sans-serif"),
          hovermode="x unified",
          margin=dict(l=10, r=10, t=35, b=10),
          xaxis=dict(
              showgrid=False,
              tickformat=tick_format,
              color="#8b949e",
              linecolor="rgba(240,246,252,0.1)",
          ),
          yaxis=dict(
              showgrid=True,
              gridcolor="rgba(240,246,252,0.06)",
              color="#8b949e",
              zeroline=False,
              range=[-0.05, 1.05],
          ),
      )
      if day_x_range:
        layout_fog["xaxis_range"] = day_x_range
      fig_fog.update_layout(**layout_fog)
      st.plotly_chart(fig_fog, use_container_width=True, config=chart_config)