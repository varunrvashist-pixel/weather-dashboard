from datetime import datetime, timezone
import zoneinfo
import gspread
from google.oauth2.service_account import Credentials
import numpy as np
import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st

# ==========================================
# 1. PAGE CONFIG & STYLING
# ==========================================
st.set_page_config(
    page_title="Belmont Microclimate Dashboard",
    page_icon="🌦️",
    layout="wide",
    initial_sidebar_state="collapsed",
)

LOCAL_TZ = zoneinfo.ZoneInfo("America/Los_Angeles")
SPREADSHEET_ID = "1YdRqfRsdRBIKEtmVNGujmUIpSGTWbYyVejcGfbVcQbI"

st.markdown(
    """
    <style>
    .block-container {
        padding-top: 1.5rem;
        padding-bottom: 2rem;
    }
    div[data-testid="stMetric"] {
        background-color: rgba(128, 128, 128, 0.06);
        border: 1px solid rgba(128, 128, 128, 0.15);
        padding: 12px 16px;
        border-radius: 10px;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


# ==========================================
# 2. DATA HELPERS & CALCULATIONS
# ==========================================
def find_col(df, candidates):
  if df is None or df.empty:
    return None
  cols_lower = {str(c).strip().lower(): c for c in df.columns}
  for cand in candidates:
    if cand.lower() in cols_lower:
      return cols_lower[cand.lower()]
  for cand in candidates:
    for col_l, orig in cols_lower.items():
      if cand.lower() in col_l:
        return orig
  return None


def get_live_badge(raw_ts, max_live_mins=15):
  if raw_ts is None or pd.isna(raw_ts):
    return "⚪ OFFLINE"
  try:
    ts = pd.to_datetime(raw_ts)
    if ts.tzinfo is None:
      ts = ts.tz_localize(LOCAL_TZ)
    else:
      ts = ts.astimezone(LOCAL_TZ)
    now_local = datetime.now(LOCAL_TZ)
    age_mins = (now_local - ts).total_seconds() / 60.0
    if age_mins <= max_live_mins:
      return "🟢 LIVE"
    elif age_mins <= 120:
      return f"🟡 STALE ({int(age_mins)}m ago)"
    else:
      return "⚪ OFFLINE"
  except Exception:
    return "⚪ OFFLINE"


def compute_diy_fog_index(df_diy, prox_span=250.0):
  """Computes a calibrated 0.0 (Clear) to 1.0 (Dense Fog) index for DIY BME280.

  Calibrated against 60k historical DIY rows:
    - Median Proximity is 1.0 (75th pct = 26); optical backscatter only spikes
      above ~30 when dense fog/condensation hits the sensor.
    - Real coastal fog (90-98% RH, spread < 3.5°F) often occurs with Proximity
    2-6,
      so thermodynamic saturation drives the 0.0-0.95 curve while optical
      backscatter and hardware Fog Detected boost dense events to 1.0.
    - Dry-air (< 78% RH) rejects midday sun-glare IR drift.
  """
  if df_diy.empty:
    return df_diy

  diy_out = df_diy.copy()

  prox_col = find_col(
      diy_out,
      ["Proximity (raw)", "Proximity", "Prox", "proximity", "IR Proximity"],
  )
  flag_col = find_col(diy_out, ["Fog Detected", "Fog Flag"])
  temp_col = find_col(diy_out, ["Temperature", "Temp", "Temp (F)", "temp_f"])
  hum_col = find_col(
      diy_out, ["Humidity (%)", "Humidity", "Relative Humidity", "hum"]
  )

  # 1. Optical Proximity Score (only active above 75th-percentile noise ceiling of 30)
  if prox_col:
    prox = pd.to_numeric(diy_out[prox_col], errors="coerce").fillna(0.0)
    prox_score = ((prox - 30.0) / prox_span).clip(0.0, 1.0)
  else:
    prox_score = pd.Series(0.0, index=diy_out.index)

  # 2. Thermodynamic Saturation Score (0.0 - 0.95) from Temperature & Humidity
  thermo_score = pd.Series(0.0, index=diy_out.index)
  rh_series = None
  if temp_col and hum_col:
    tf = pd.to_numeric(
        diy_out[temp_col].astype(str).str.replace(r"[^\d.-]", "", regex=True),
        errors="coerce",
    )
    rh = pd.to_numeric(
        diy_out[hum_col].astype(str).str.replace(r"[^\d.-]", "", regex=True),
        errors="coerce",
    )
    rh_series = rh

    tc = (tf - 32.0) * 5.0 / 9.0
    rh_safe = rh.clip(1.0, 100.0)
    alpha = ((17.27 * tc) / (237.7 + tc)) + np.log(rh_safe / 100.0)
    dew_f = ((237.7 * alpha) / (17.27 - alpha)) * 9.0 / 5.0 + 32.0
    spread_f = (tf - dew_f).clip(lower=0.0)

    spread_factor = ((4.5 - spread_f) / 4.5).clip(0.0, 1.0)
    rh_factor = ((rh - 82.0) / 17.0).clip(0.0, 1.0)
    thermo_score = (
        0.95 * (spread_factor**0.75) * (rh_factor**0.85)
    ).fillna(0.0)

  # Reject dry-air / midday sun-glare IR drift
  if rh_series is not None:
    prox_score = np.where(rh_series < 78.0, 0.0, prox_score)

  combined_fog = np.maximum(prox_score, thermo_score)

  # 3. Hardware Fog Detected Flag override
  if flag_col:
    fog_flag = pd.to_numeric(diy_out[flag_col], errors="coerce").fillna(0)
    combined_fog = np.where(
        fog_flag >= 1, np.maximum(combined_fog, 0.90), combined_fog
    )

  diy_out["Fog Index"] = (
      pd.Series(combined_fog, index=diy_out.index).clip(0.0, 1.0).round(2)
  )
  return diy_out


def compute_diy_daily_rain(df_diy):
  """Computes (today_rain_in, cumulative_rain_series) for a cumulative Rain column.

  Sums positive row-to-row deltas within each calendar day so midnight resets
  and mid-day board reboots never double-count or lose earlier rainfall.
  """
  if df_diy.empty:
    return 0.0, pd.Series(dtype=float)

  rain_col = find_col(
      df_diy, ["Rain", "Rain (in)", "Precipitation", "Daily Rain"]
  )
  if not rain_col:
    return 0.0, pd.Series(0.0, index=df_diy.index)

  rain_vals = (
      pd.to_numeric(df_diy[rain_col], errors="coerce").ffill().fillna(0.0)
  )
  deltas = rain_vals.diff().fillna(rain_vals.iloc[0]).clip(lower=0.0)

  ts_col = find_col(df_diy, ["Timestamp", "Date/Time", "Time"])
  if ts_col:
    ts = pd.to_datetime(df_diy[ts_col], errors="coerce")
    valid_dates = ts.dt.date.dropna()
    if not valid_dates.empty:
      latest_date = valid_dates.iloc[-1]
      today_mask = ts.dt.date == latest_date
      today_rain = round(float(deltas[today_mask].sum()), 3)
      cum_curve = deltas.groupby(ts.dt.date).cumsum().round(3)
      return today_rain, cum_curve

  return round(float(rain_vals.iloc[-1]), 3), rain_vals.round(3)


def compute_metar_fog_index(df_metar):
  """Computes a normalized 0.0–1.0 Fog Index from KSQL visibility & weather code."""
  if df_metar.empty:
    return df_metar

  out = df_metar.copy()
  vis_col = find_col(out, ["Visibility", "Visibility (mi)", "vis_mi"])
  wx_col = find_col(out, ["Weather", "Conditions", "Present Weather", "wx"])
  temp_col = find_col(out, ["Temperature", "Temp", "Temp (F)"])
  hum_col = find_col(out, ["Humidity", "Humidity (%)", "Relative Humidity"])

  vis_score = pd.Series(0.0, index=out.index)
  if vis_col:
    vis = pd.to_numeric(
        out[vis_col].astype(str).str.replace(r"[^\d.]", "", regex=True),
        errors="coerce",
    ).fillna(10.0)
    vis_score = ((6.0 - vis) / 5.75).clip(0.0, 1.0)

  wx_boost = pd.Series(0.0, index=out.index)
  if wx_col:
    wx_str = out[wx_col].astype(str).str.upper()
    wx_boost = np.where(
        wx_str.str.contains("FG"),
        0.85,
        np.where(wx_str.str.contains("BR|HZ"), 0.35, 0.0),
    )

  # Suppress dry haze from scoring as dense fog when RH < 80%
  if hum_col:
    rh = pd.to_numeric(
        out[hum_col].astype(str).str.replace(r"[^\d.-]", "", regex=True),
        errors="coerce",
    ).fillna(85.0)
    vis_score = np.where(rh < 80.0, vis_score * 0.25, vis_score)

  fog_idx = np.maximum(vis_score, wx_boost)
  out["Fog Index"] = (
      pd.Series(fog_idx, index=out.index).clip(0.0, 1.0).round(2)
  )
  return out


def fog_tier_label(val):
  if val is None or pd.isna(val):
    return "N/A"
  if val < 0.10:
    return "Clear"
  elif val < 0.25:
    return "Trace Mist"
  elif val < 0.45:
    return "Light Fog"
  elif val < 0.65:
    return "Moderate Fog"
  elif val < 0.85:
    return "Thick Fog"
  else:
    return "Dense Fog"


# ==========================================
# 3. DATA LOADING (CACHED)
# ==========================================
@st.cache_data(ttl=60)
def load_sheet_data():
  scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
  if "gcp_service_account" in st.secrets:
    creds = Credentials.from_service_account_info(
        dict(st.secrets["gcp_service_account"]), scopes=scopes
    )
  else:
    creds = Credentials.from_service_account_file(
        "cloud_key.json", scopes=scopes
    )

  gc = gspread.authorize(creds)
  sh = gc.open_by_key(SPREADSHEET_ID)

  # Load DIY Station (Sheet 1) - take recent 4,500 rows (~3 days) for fast rendering
  ws_diy = sh.sheet1
  all_vals = ws_diy.get_all_values()
  if len(all_vals) > 1:
    headers = all_vals[0]
    rows = all_vals[-4500:] if len(all_vals) > 4501 else all_vals[1:]
    df_diy = pd.DataFrame(rows, columns=headers)
  else:
    df_diy = pd.DataFrame()

  # Load Tempest & METAR tabs if present in workbook
  df_tempest = pd.DataFrame()
  df_metar = pd.DataFrame()
  for ws in sh.worksheets()[1:]:
    title_l = ws.title.lower()
    vals = ws.get_all_values()
    if len(vals) <= 1:
      continue
    sub_rows = vals[-2500:] if len(vals) > 2501 else vals[1:]
    sub_df = pd.DataFrame(sub_rows, columns=vals[0])
    if "tempest" in title_l and df_tempest.empty:
      df_tempest = sub_df
    elif ("metar" in title_l or "ksql" in title_l) and df_metar.empty:
      df_metar = sub_df

  return df_diy, df_tempest, df_metar


@st.cache_data(ttl=300)
def fetch_live_ksql_metar():
  """Fallback live KSQL METAR fetch from AviationWeather.gov if sheet tab is empty."""
  try:
    url = "https://aviationweather.gov/api/data/metar?ids=KSQL&format=json&hours=48"
    resp = requests.get(url, timeout=8)
    if resp.status_code != 200:
      return pd.DataFrame()
    data = resp.json()
    records = []
    for obs in data:
      ts_utc = pd.to_datetime(obs.get("reportTime"), utc=True, errors="coerce")
      ts_local = (
          ts_utc.tz_convert(LOCAL_TZ).tz_localize(None)
          if pd.notna(ts_utc)
          else None
      )
      temp_c = obs.get("temp")
      dewp_c = obs.get("dewp")
      temp_f = round(temp_c * 9.0 / 5.0 + 32.0, 1) if temp_c is not None else None
      rh = None
      if temp_c is not None and dewp_c is not None:
        es = 6.112 * np.exp((17.67 * temp_c) / (temp_c + 243.5))
        e = 6.112 * np.exp((17.67 * dewp_c) / (dewp_c + 243.5))
        rh = round(min(100.0, max(0.0, (e / es) * 100.0)), 1)
      vis = obs.get("visib")
      if isinstance(vis, str) and "+" in vis:
        vis = float(vis.replace("+", ""))
      records.append({
          "Timestamp": ts_local,
          "Temperature": temp_f,
          "Humidity (%)": rh,
          "Pressure": obs.get("altim"),
          "Wind Speed (mph)": (
              round(obs["wspd"] * 1.15078, 1)
              if obs.get("wspd") is not None
              else None
          ),
          "Visibility": vis,
          "Weather": obs.get("wxString", ""),
          "Rain": obs.get("precip", 0.0) or 0.0,
      })
    df_m = pd.DataFrame(records).dropna(subset=["Timestamp"]).sort_values("Timestamp")
    return compute_metar_fog_index(df_m)
  except Exception:
    return pd.DataFrame()


def prepare_station_df(df_raw, is_diy=False, is_metar=False):
  if df_raw is None or df_raw.empty:
    return pd.DataFrame()
  df = df_raw.copy()
  ts_col = find_col(df, ["Timestamp", "Date/Time", "Time", "Date"])
  if not ts_col:
    return pd.DataFrame()
  df["Timestamp"] = pd.to_datetime(df[ts_col], errors="coerce")
  df = df.dropna(subset=["Timestamp"]).sort_values("Timestamp").reset_index(drop=True)

  # Filter out single-cycle I2C 0xFFFF hardware glitches (e.g. Temp > 140°F)
  temp_col = find_col(df, ["Temperature", "Temp", "Temp (F)"])
  if temp_col:
    df[temp_col] = pd.to_numeric(
        df[temp_col].astype(str).str.replace(r"[^\d.-]", "", regex=True),
        errors="coerce",
    )
    df = df[(df[temp_col].isna()) | ((df[temp_col] > -30) & (df[temp_col] < 140))]

  hum_col = find_col(df, ["Humidity (%)", "Humidity", "Relative Humidity"])
  if hum_col:
    df[hum_col] = pd.to_numeric(
        df[hum_col].astype(str).str.replace(r"[^\d.-]", "", regex=True),
        errors="coerce",
    )

  press_col = find_col(df, ["Pressure", "Barometer", "Pressure (hPa)"])
  if press_col:
    df[press_col] = pd.to_numeric(
        df[press_col].astype(str).str.replace(r"[^\d.-]", "", regex=True),
        errors="coerce",
    )

  wind_col = find_col(df, ["Wind Speed (mph)", "Wind Speed", "Wind"])
  if wind_col:
    df[wind_col] = pd.to_numeric(
        df[wind_col].astype(str).str.replace(r"[^\d.-]", "", regex=True),
        errors="coerce",
    )

  if is_diy:
    df = compute_diy_fog_index(df)
    _, cum_rain = compute_diy_daily_rain(df)
    df["Daily Cumulative Rain (in)"] = cum_rain
  elif is_metar:
    df = compute_metar_fog_index(df)

  return df


def extract_station_metrics(df):
  if df is None or df.empty:
    return None
  latest = df.iloc[-1]
  ts = latest["Timestamp"]

  temp_col = find_col(df, ["Temperature", "Temp", "Temp (F)"])
  hum_col = find_col(df, ["Humidity (%)", "Humidity", "Relative Humidity"])
  press_col = find_col(df, ["Pressure", "Barometer", "Pressure (hPa)"])
  wind_col = find_col(df, ["Wind Speed (mph)", "Wind Speed", "Wind"])
  vis_col = find_col(df, ["Visibility", "Visibility (mi)"])

  temp_val = latest[temp_col] if temp_col and pd.notna(latest[temp_col]) else None
  hum_val = latest[hum_col] if hum_col and pd.notna(latest[hum_col]) else None
  press_val = latest[press_col] if press_col and pd.notna(latest[press_col]) else None
  wind_val = latest[wind_col] if wind_col and pd.notna(latest[wind_col]) else None
  vis_val = latest[vis_col] if vis_col and pd.notna(latest[vis_col]) else None
  fog_val = (
      float(latest["Fog Index"])
      if "Fog Index" in df.columns and pd.notna(latest["Fog Index"])
      else None
  )

  # Daily cumulative rainfall for latest calendar day
  if "Daily Cumulative Rain (in)" in df.columns:
    rain_today = float(df["Daily Cumulative Rain (in)"].iloc[-1])
  else:
    rain_col = find_col(df, ["Daily Rain", "Rain (in)", "Rain", "Precipitation"])
    if rain_col:
      r_series = pd.to_numeric(df[rain_col], errors="coerce").fillna(0.0)
      today_mask = df["Timestamp"].dt.date == ts.date()
      # If already cumulative today, take max; otherwise sum increments
      r_today = r_series[today_mask]
      if len(r_today) > 1 and r_today.is_monotonic_increasing:
        rain_today = float(r_today.max())
      else:
        rain_today = float(r_today.diff().fillna(r_today.iloc[0]).clip(lower=0.0).sum())
    else:
      rain_today = 0.0

  return {
      "raw_ts": ts,
      "time_str": ts.strftime("%b %d, %I:%M %p"),
      "temp_val": temp_val,
      "temp_str": f"{temp_val:.1f} °F" if temp_val is not None else "N/A",
      "hum_val": hum_val,
      "hum_str": f"{hum_val:.1f}%" if hum_val is not None else "N/A",
      "press_str": f"{press_val:.1f} hPa" if press_val is not None else "N/A",
      "wind_str": f"{wind_val:.1f} mph" if wind_val is not None else "N/A",
      "vis_str": f"{vis_val} mi" if vis_val is not None else "N/A",
      "fog_val": fog_val,
      "fog_str": f"{fog_val:.2f} ({fog_tier_label(fog_val)})" if fog_val is not None else "N/A",
      "rain_today": rain_today,
      "rain_str": f"{rain_today:.2f} in",
  }


# ==========================================
# 4. LOAD & NORMALIZE ALL STATIONS
# ==========================================
raw_diy, raw_tempest, raw_metar = load_sheet_data()
df_diy = prepare_station_df(raw_diy, is_diy=True)
df_tempest = prepare_station_df(raw_tempest)
df_metar = prepare_station_df(raw_metar, is_metar=True)

if df_metar.empty:
  df_metar = fetch_live_ksql_metar()

# ==========================================
# 5. TOP NAVIGATION & TIMEFRAME CONTROLS
# ==========================================
nav_col1, nav_col2, nav_col3 = st.columns([3, 1.5, 0.7])
with nav_col1:
  page = st.radio(
      "Navigation",
      ["🌡️ DIY BME280", "⚡ Tempest Station", "🛫 KSQL METAR", "📊 Station Comparison"],
      horizontal=True,
      label_visibility="collapsed",
  )
with nav_col2:
  timeframe = st.selectbox(
      "Window",
      ["Last 6 Hours", "Last 24 Hours", "Last 48 Hours", "All Loaded"],
      index=1,
      label_visibility="collapsed",
  )
with nav_col3:
  if st.button("🔄 Refresh", use_container_width=True):
    st.cache_data.clear()
    st.rerun()


def filter_timeframe(df, window_label):
  if df is None or df.empty or window_label == "All Loaded":
    return df
  hours_map = {"Last 6 Hours": 6, "Last 24 Hours": 24, "Last 48 Hours": 48}
  hrs = hours_map.get(window_label, 24)
  cutoff = df["Timestamp"].max() - pd.Timedelta(hours=hrs)
  return df[df["Timestamp"] >= cutoff].copy()


# ==========================================
# 6. PAGE VIEWS
# ==========================================
def render_single_station(df, title, accent_color, max_live_mins=15, is_diy=False, is_metar=False):
  m = extract_station_metrics(df)
  badge = get_live_badge(m["raw_ts"] if m else None, max_live_mins=max_live_mins)
  st.markdown(f"### {title} &nbsp; {badge}")

  if not m:
    st.warning("No recent observations available for this station.")
    return

  c1, c2, c3, c4, c5 = st.columns(5)
  c1.metric("Temperature", m["temp_str"])
  c2.metric("Humidity", m["hum_str"])
  c3.metric("Daily Rain (Today)", m["rain_str"])
  c4.metric("Wind Speed", m["wind_str"])
  if is_diy or is_metar:
    c5.metric("Fog Index (0–1)", m["fog_str"])
  else:
    c5.metric("Pressure", m["press_str"])

  st.caption(f"Last updated: {m['time_str']} PT")

  df_win = filter_timeframe(df, timeframe)
  if df_win.empty:
    return

  temp_col = find_col(df_win, ["Temperature", "Temp", "Temp (F)"])
  hum_col = find_col(df_win, ["Humidity (%)", "Humidity", "Relative Humidity"])

  col_a, col_b = st.columns(2)
  with col_a:
    if temp_col:
      fig_t = go.Figure()
      fig_t.add_trace(
          go.Scatter(
              x=df_win["Timestamp"],
              y=df_win[temp_col],
              mode="lines",
              name="Temp (°F)",
              line=dict(color=accent_color, width=2),
          )
      )
      fig_t.update_layout(
          title="Temperature (°F)",
          height=300,
          margin=dict(l=10, r=10, t=40, b=10),
      )
      st.plotly_chart(fig_t, use_container_width=True)

  with col_b:
    if hum_col:
      fig_h = go.Figure()
      fig_h.add_trace(
          go.Scatter(
              x=df_win["Timestamp"],
              y=df_win[hum_col],
              mode="lines",
              name="Humidity (%)",
              line=dict(color="#1f77b4", width=2),
          )
      )
      fig_h.update_layout(
          title="Relative Humidity (%)",
          height=300,
          margin=dict(l=10, r=10, t=40, b=10),
          yaxis=dict(range=[0, 105]),
      )
      st.plotly_chart(fig_h, use_container_width=True)

  col_c, col_d = st.columns(2)
  with col_c:
    # Daily Cumulative Rain Curve (never sums raw cumulative rows)
    fig_r = go.Figure()
    if "Daily Cumulative Rain (in)" in df_win.columns:
      fig_r.add_trace(
          go.Scatter(
              x=df_win["Timestamp"],
              y=df_win["Daily Cumulative Rain (in)"],
              mode="lines",
              fill="tozeroy",
              name="Daily Cumulative Rain (in)",
              line=dict(color="#2ca02c", width=2),
          )
      )
    else:
      rain_col = find_col(df_win, ["Daily Rain", "Rain (in)", "Rain", "Precipitation"])
      if rain_col:
        r_vals = pd.to_numeric(df_win[rain_col], errors="coerce").fillna(0.0)
        fig_r.add_trace(
            go.Scatter(
                x=df_win["Timestamp"],
                y=r_vals,
                mode="lines",
                fill="tozeroy",
                name="Rain (in)",
                line=dict(color="#2ca02c", width=2),
            )
        )
    fig_r.update_layout(
        title="Daily Cumulative Rainfall (in)",
        height=300,
        margin=dict(l=10, r=10, t=40, b=10),
    )
    st.plotly_chart(fig_r, use_container_width=True)

  with col_d:
    if "Fog Index" in df_win.columns:
      tiers = [fog_tier_label(v) for v in df_win["Fog Index"]]
      fig_f = go.Figure()
      fig_f.add_trace(
          go.Scatter(
              x=df_win["Timestamp"],
              y=df_win["Fog Index"],
              mode="lines",
              fill="tozeroy",
              name="Fog Index",
              text=tiers,
              hovertemplate="%{x}<br>Fog Index: %{y:.2f} (%{text})<extra></extra>",
              line=dict(color="#ff7f0e", width=2),
          )
      )
      fig_f.update_layout(
          title="Normalized Fog Index (0 = Clear, 1 = Dense Fog)",
          height=300,
          margin=dict(l=10, r=10, t=40, b=10),
          yaxis=dict(range=[0, 1.05]),
      )
      st.plotly_chart(fig_f, use_container_width=True)


if page == "🌡️ DIY BME280":
  render_single_station(df_diy, "DIY BME280 Weather Station", "#ff7f0e", max_live_mins=15, is_diy=True)

elif page == "⚡ Tempest Station":
  render_single_station(df_tempest, "WeatherFlow Tempest Station", "#00b4d8", max_live_mins=15)

elif page == "🛫 KSQL METAR":
  render_single_station(df_metar, "San Carlos Airport (KSQL METAR)", "#2ca02c", max_live_mins=65, is_metar=True)

elif page == "📊 Station Comparison":
  comp_hdr1, comp_hdr2 = st.columns([3, 1.2])
  with comp_hdr1:
    st.markdown("### 📊 DIY BME280 vs. Reference Station")
  with comp_hdr2:
    ref_choice = st.radio(
        "Compare DIY against:",
        ["Tempest", "METAR (KSQL)"],
        horizontal=True,
        label_visibility="collapsed",
    )

  m_diy = extract_station_metrics(df_diy)

  if ref_choice == "Tempest":
    target_df = df_tempest
    with st.container(border=True):
      m_ref = extract_station_metrics(df_tempest)
      status_tag = get_live_badge(m_ref["raw_ts"] if m_ref else None, max_live_mins=15)
      st.markdown(
          f"<div style='display:flex; justify-content:space-between; align-items:center;'>"
          f"<b>⚡ Tempest vs. DIY BME280</b>{status_tag}</div>",
          unsafe_allow_html=True,
      )
      if m_ref and m_diy:
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Tempest Temp", m_ref["temp_str"], f"DIY: {m_diy['temp_str']}")
        c2.metric("Tempest Humidity", m_ref["hum_str"], f"DIY: {m_diy['hum_str']}")
        c3.metric("Tempest Daily Rain", m_ref["rain_str"])
        c4.metric("DIY Daily Rain", m_diy["rain_str"])
        st.caption(f"Tempest updated: {m_ref['time_str']} • DIY updated: {m_diy['time_str']}")
      else:
        st.warning("Waiting for live Tempest + DIY observations.")
  else:
    target_df = df_metar
    with st.container(border=True):
      m_metar = extract_station_metrics(df_metar)
      status_tag = get_live_badge(m_metar["raw_ts"] if m_metar else None, max_live_mins=65)
      st.markdown(
          f"<div style='display:flex; justify-content:space-between; align-items:center;'>"
          f"<b>🛫 KSQL METAR vs. DIY BME280</b>{status_tag}</div>",
          unsafe_allow_html=True,
      )
      if m_metar and m_diy:
        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric("METAR Temp", m_metar["temp_str"], f"DIY: {m_diy['temp_str']}")
        m2.metric("METAR Humidity", m_metar["hum_str"], f"DIY: {m_diy['hum_str']}")
        m3.metric("Visibility", m_metar["vis_str"])
        m4.metric("METAR Fog Index", f"{m_metar['fog_val']:.2f}" if m_metar["fog_val"] is not None else "N/A")
        m5.metric("DIY Fog Index", f"{m_diy['fog_val']:.2f}" if m_diy["fog_val"] is not None else "N/A")
        st.caption(f"METAR updated: {m_metar['time_str']} • DIY updated: {m_diy['time_str']}")
      else:
        st.warning("No live data available for KSQL METAR.")

  diy_win = filter_timeframe(df_diy, timeframe)
  ref_win = filter_timeframe(target_df, timeframe)

  # Temperature Overlay
  fig_ct = go.Figure()
  t_diy_col = find_col(diy_win, ["Temperature", "Temp", "Temp (F)"])
  t_ref_col = find_col(ref_win, ["Temperature", "Temp", "Temp (F)"])
  if t_diy_col:
    fig_ct.add_trace(
        go.Scatter(
            x=diy_win["Timestamp"],
            y=diy_win[t_diy_col],
            mode="lines",
            name="DIY BME280 (°F)",
            line=dict(color="#ff7f0e", width=2),
        )
    )
  if t_ref_col:
    fig_ct.add_trace(
        go.Scatter(
            x=ref_win["Timestamp"],
            y=ref_win[t_ref_col],
            mode="lines",
            name=f"{ref_choice} (°F)",
            line=dict(color="#2ca02c" if ref_choice == "METAR (KSQL)" else "#00b4d8", width=2),
        )
    )
  fig_ct.update_layout(title="Temperature Comparison (°F)", height=320, margin=dict(l=10, r=10, t=40, b=10))
  st.plotly_chart(fig_ct, use_container_width=True)

  # Humidity Overlay
  fig_ch = go.Figure()
  h_diy_col = find_col(diy_win, ["Humidity (%)", "Humidity", "Relative Humidity"])
  h_ref_col = find_col(ref_win, ["Humidity (%)", "Humidity", "Relative Humidity"])
  if h_diy_col:
    fig_ch.add_trace(
        go.Scatter(
            x=diy_win["Timestamp"],
            y=diy_win[h_diy_col],
            mode="lines",
            name="DIY BME280 (%)",
            line=dict(color="#ff7f0e", width=2),
        )
    )
  if h_ref_col:
    fig_ch.add_trace(
        go.Scatter(
            x=ref_win["Timestamp"],
            y=ref_win[h_ref_col],
            mode="lines",
            name=f"{ref_choice} (%)",
            line=dict(color="#2ca02c" if ref_choice == "METAR (KSQL)" else "#00b4d8", width=2),
        )
    )
  fig_ch.update_layout(
      title="Relative Humidity Comparison (%)",
      height=320,
      margin=dict(l=10, r=10, t=40, b=10),
      yaxis=dict(range=[0, 105]),
  )
  st.plotly_chart(fig_ch, use_container_width=True)

  # Fog Index Comparison (shown when METAR is selected)
  if ref_choice == "METAR (KSQL)":
    fig_cf = go.Figure()
    if "Fog Index" in diy_win.columns:
      diy_tiers = [fog_tier_label(v) for v in diy_win["Fog Index"]]
      fig_cf.add_trace(
          go.Scatter(
              x=diy_win["Timestamp"],
              y=diy_win["Fog Index"],
              mode="lines",
              name="DIY BME280 Fog Index",
              text=diy_tiers,
              hovertemplate="%{x}<br>DIY Fog: %{y:.2f} (%{text})<extra></extra>",
              line=dict(color="#ff7f0e", width=2.2),
          )
      )
    if "Fog Index" in ref_win.columns:
      metar_tiers = [fog_tier_label(v) for v in ref_win["Fog Index"]]
      fig_cf.add_trace(
          go.Scatter(
              x=ref_win["Timestamp"],
              y=ref_win["Fog Index"],
              mode="lines+markers",
              name="KSQL METAR Fog Index",
              text=metar_tiers,
              hovertemplate="%{x}<br>METAR Fog: %{y:.2f} (%{text})<extra></extra>",
              line=dict(color="#2ca02c", width=2.2),
          )
      )
    fig_cf.update_layout(
        title="Normalized Fog Index (0 = Clear, 1 = Dense Fog)",
        height=320,
        margin=dict(l=10, r=10, t=40, b=10),
        yaxis=dict(range=[0, 1.05]),
    )
    st.plotly_chart(fig_cf, use_container_width=True)