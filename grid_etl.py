import argparse
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import gspread
import numpy as np
import pandas as pd
import requests
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials

PROJECT_DIR = Path(__file__).resolve().parent

# Load local .env file when running on your machine (ignored on GitHub Actions)
load_dotenv(dotenv_path=PROJECT_DIR / ".env", override=False)


# ==============================================================================
# CONFIGURATION
# ==============================================================================
EIA_BASE_URL = "https://api.eia.gov/v2/electricity/rto"

# 13 EIA Lower-48 geographic regions (matching EIA_Regions_Lookup tab, 100% mainland USA)
EIA_REGIONS = ["CAL", "CAR", "CENT", "FLA", "MIDA", "MIDW", "NE", "NW", "NY", "SE", "SW", "TEN", "TEX"]

# Target Google Sheets tab names (lookup tabs remain untouched)
TAB_SUMMARY = "Daily_Grid_Summary"
TAB_FUEL_MIX = "Daily_Fuel_Mix"
TAB_HOURLY = "Hourly_Grid_Detail"
DEFAULT_HOURLY_DAYS = 365

# EIA fueltype codes -> clean 7-bucket dashboard taxonomy
FUEL_BUCKET_MAP = {
    "NG": "Natural Gas",
    "COL": "Coal",
    "NUC": "Nuclear",
    "WAT": "Hydro",
    "SUN": "Solar",
    "SNB": "Solar",           # Solar + Integrated Battery
    "WND": "Wind",
    "WNB": "Wind",            # Wind + Integrated Battery
    "GEO": "Other / Storage",
    "OIL": "Other / Storage",
    "PS": "Other / Storage",  # Pumped Storage
    "BAT": "Other / Storage", # Battery Storage
    "OES": "Other / Storage",
    "UES": "Other / Storage",
    "OTH": "Other / Storage",
    "UNK": "Other / Storage",
}

SOLAR_CODES = {"SUN", "SNB"}
WIND_CODES = {"WND", "WNB"}
RENEWABLE_CODES = {"WND", "WNB", "SUN", "SNB", "WAT", "GEO"}
VRE_CODES = {"WND", "WNB", "SUN", "SNB"}
ZERO_CARBON_CODES = RENEWABLE_CODES | {"NUC"}

# U.S. average generation emission factors (lbs CO2 per MWh)
EMISSION_FACTORS_LB_MWH = {
    "COL": 2310.0,
    "NG": 960.0,
    "OIL": 2460.0,
}


# ==============================================================================
# EIA API CLIENT (WITH PAGINATION & RETRIES)
# ==============================================================================
_HTTP_SESSION = requests.Session()


def fetch_eia_paginated(
    route: str,
    api_key: str,
    start_str: str,
    end_str: str,
    facets: dict[str, list[str]],
    session: requests.Session | None = None,
) -> pd.DataFrame:
    """Pull hourly UTC records from an EIA API v2 route with automatic pagination."""
    http = session or _HTTP_SESSION
    url = f"{EIA_BASE_URL}/{route}/data/"
    all_rows: list[dict] = []
    offset = 0
    page_size = 5000

    while True:
        params: list[tuple[str, str]] = [
            ("api_key", api_key),
            ("frequency", "hourly"),
            ("data[0]", "value"),
            ("start", start_str),
            ("end", end_str),
            ("sort[0][column]", "period"),
            ("sort[0][direction]", "asc"),
            ("offset", str(offset)),
            ("length", str(page_size)),
        ]
        for facet_key, values in facets.items():
            for v in values:
                params.append((f"facets[{facet_key}][]", v))

        response_json: dict | None = None
        for attempt in range(4):
            try:
                resp = http.get(url, params=params, timeout=60)
                if resp.status_code in (429, 500, 502, 503, 504):
                    time.sleep(2 ** (attempt + 1))
                    continue
                resp.raise_for_status()
                response_json = resp.json()
                if "error" in response_json:
                    raise RuntimeError(f"EIA API error: {response_json['error']}")
                break
            except requests.RequestException as exc:
                if attempt == 3:
                    raise RuntimeError(
                        f"EIA request failed for {route} ({start_str}..{end_str}): {exc}"
                    ) from exc
                time.sleep(2 ** (attempt + 1))

        assert response_json is not None
        batch = response_json.get("response", {}).get("data", [])
        if not batch:
            break

        all_rows.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size
        time.sleep(0.15)

    if not all_rows:
        return pd.DataFrame()

    df = pd.DataFrame(all_rows)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df["period_dt"] = pd.to_datetime(df["period"], format="%Y-%m-%dT%H", utc=True, errors="coerce")
    df = df.dropna(subset=["period_dt"])
    df["Date_UTC"] = df["period_dt"].dt.strftime("%Y-%m-%d")
    return df


# ==============================================================================
# TRANSFORMATIONS & CUSTOM ENGINEERING KPIs
# ==============================================================================
def build_grid_tables(
    region_df: pd.DataFrame,
    fuel_df: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Compute Daily_Grid_Summary, Daily_Fuel_Mix, and Hourly_Grid_Detail."""
    if region_df.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()

    # 1. Pivot hourly region-data (D, DF, NG, TI)
    reg_piv = (
        region_df.pivot_table(
            index=["respondent", "period_dt", "Date_UTC"],
            columns="type",
            values="value",
            aggfunc="mean",
        )
        .reset_index()
        .sort_values(["respondent", "period_dt"])
    )
    for col in ["D", "DF", "NG", "TI"]:
        if col not in reg_piv.columns:
            reg_piv[col] = np.nan

    # 2. Prepare hourly Wind + Solar for Net Load Ramp and Hourly Detail
    if not fuel_df.empty:
        solar_hourly = (
            fuel_df[fuel_df["fueltype"].isin(SOLAR_CODES)]
            .groupby(["respondent", "period_dt"], as_index=False)["value"]
            .sum()
            .rename(columns={"value": "Solar_MWh"})
        )
        wind_hourly = (
            fuel_df[fuel_df["fueltype"].isin(WIND_CODES)]
            .groupby(["respondent", "period_dt"], as_index=False)["value"]
            .sum()
            .rename(columns={"value": "Wind_MWh"})
        )
        reg_piv = reg_piv.merge(solar_hourly, on=["respondent", "period_dt"], how="left")
        reg_piv = reg_piv.merge(wind_hourly, on=["respondent", "period_dt"], how="left")
        reg_piv["Solar_MWh"] = reg_piv["Solar_MWh"].fillna(0.0)
        reg_piv["Wind_MWh"] = reg_piv["Wind_MWh"].fillna(0.0)
        reg_piv["VRE_MWh"] = reg_piv["Solar_MWh"] + reg_piv["Wind_MWh"]
    else:
        reg_piv["Solar_MWh"] = 0.0
        reg_piv["Wind_MWh"] = 0.0
        reg_piv["VRE_MWh"] = 0.0

    # Net Load = Demand - (Solar + Wind)
    reg_piv["Net_Load_MW"] = reg_piv["D"] - reg_piv["VRE_MWh"]

    # Hourly diffs guarded by exact 1-hour and 3-hour time deltas per grid
    reg_piv["dt_1h"] = reg_piv.groupby("respondent")["period_dt"].diff(1).dt.total_seconds()
    reg_piv["dt_3h"] = reg_piv.groupby("respondent")["period_dt"].diff(3).dt.total_seconds()
    reg_piv["ramp_1h"] = np.where(
        reg_piv["dt_1h"] == 3600,
        reg_piv.groupby("respondent")["Net_Load_MW"].diff(1),
        np.nan,
    )
    reg_piv["ramp_3h"] = np.where(
        reg_piv["dt_3h"] == 10800,
        reg_piv.groupby("respondent")["Net_Load_MW"].diff(3),
        np.nan,
    )

    # Hourly absolute percentage error for true MAPE
    reg_piv["ape_pct"] = np.where(
        (reg_piv["D"].notna()) & (reg_piv["D"] > 0) & (reg_piv["DF"].notna()),
        (reg_piv["D"] - reg_piv["DF"]).abs() / reg_piv["D"] * 100.0,
        np.nan,
    )

    # 3. Aggregate daily operational summary
    summary = (
        reg_piv.groupby(["Date_UTC", "respondent"], as_index=False)
        .agg(
            Hours_Reported=("D", lambda s: int(s.notna().sum())),
            Demand_MWh=("D", "sum"),
            Forecast_Demand_MWh=("DF", "sum"),
            Peak_Demand_MW=("D", "max"),
            Min_Demand_MW=("D", "min"),
            Mean_Demand_MW=("D", "mean"),
            Net_Gen_MWh=("NG", "sum"),
            Total_Interchange_MWh=("TI", "sum"),
            Forecast_MAPE_Pct=("ape_pct", "mean"),
            Max_1Hr_Net_Load_Ramp_MW=("ramp_1h", "max"),
            Max_3Hr_Net_Load_Ramp_MW=("ramp_3h", "max"),
        )
        .rename(columns={"respondent": "Respondent_Code"})
    )

    summary["Load_Factor"] = np.where(
        summary["Peak_Demand_MW"] > 0,
        summary["Mean_Demand_MW"] / summary["Peak_Demand_MW"],
        np.nan,
    )
    summary["Peak_to_Trough_Ratio"] = np.where(
        summary["Min_Demand_MW"] > 0,
        summary["Peak_Demand_MW"] / summary["Min_Demand_MW"],
        np.nan,
    )
    summary["Forecast_Bias_Pct"] = np.where(
        summary["Forecast_Demand_MWh"] > 0,
        (summary["Demand_MWh"] - summary["Forecast_Demand_MWh"]) / summary["Forecast_Demand_MWh"] * 100.0,
        np.nan,
    )
    summary["Net_Import_Export_Pct"] = np.where(
        summary["Demand_MWh"] > 0,
        summary["Total_Interchange_MWh"] / summary["Demand_MWh"] * 100.0,
        np.nan,
    )
    summary = summary.drop(columns=["Mean_Demand_MW"])

    # 4. Aggregate Fuel Mix & Carbon / Renewable KPIs
    if fuel_df.empty:
        for col in [
            "Renewable_Share_Pct",
            "Zero_Carbon_Share_Pct",
            "VRE_Share_Pct",
            "Est_Carbon_Intensity_lb_MWh",
        ]:
            summary[col] = np.nan
        fuel_mix_daily = pd.DataFrame()
    else:
        f = fuel_df.copy()
        f["Fuel_Category"] = f["fueltype"].map(FUEL_BUCKET_MAP).fillna("Other / Storage")
        f["pos_mwh"] = f["value"].clip(lower=0.0).fillna(0.0)
        f["ef_lb_mwh"] = f["fueltype"].map(EMISSION_FACTORS_LB_MWH).fillna(0.0)
        f["co2_lbs"] = f["pos_mwh"] * f["ef_lb_mwh"]
        f["ren_pos"] = np.where(f["fueltype"].isin(RENEWABLE_CODES), f["pos_mwh"], 0.0)
        f["zc_pos"] = np.where(f["fueltype"].isin(ZERO_CARBON_CODES), f["pos_mwh"], 0.0)
        f["vre_pos"] = np.where(f["fueltype"].isin(VRE_CODES), f["pos_mwh"], 0.0)

        fuel_kpis = (
            f.groupby(["Date_UTC", "respondent"], as_index=False)
            .agg(
                pos_gen_total=("pos_mwh", "sum"),
                ren_total=("ren_pos", "sum"),
                zc_total=("zc_pos", "sum"),
                vre_total=("vre_pos", "sum"),
                co2_lbs_total=("co2_lbs", "sum"),
            )
            .rename(columns={"respondent": "Respondent_Code"})
        )

        fuel_kpis["Renewable_Share_Pct"] = np.where(
            fuel_kpis["pos_gen_total"] > 0,
            fuel_kpis["ren_total"] / fuel_kpis["pos_gen_total"] * 100.0,
            np.nan,
        )
        fuel_kpis["Zero_Carbon_Share_Pct"] = np.where(
            fuel_kpis["pos_gen_total"] > 0,
            fuel_kpis["zc_total"] / fuel_kpis["pos_gen_total"] * 100.0,
            np.nan,
        )
        fuel_kpis["VRE_Share_Pct"] = np.where(
            fuel_kpis["pos_gen_total"] > 0,
            fuel_kpis["vre_total"] / fuel_kpis["pos_gen_total"] * 100.0,
            np.nan,
        )
        fuel_kpis["Est_Carbon_Intensity_lb_MWh"] = np.where(
            fuel_kpis["pos_gen_total"] > 0,
            fuel_kpis["co2_lbs_total"] / fuel_kpis["pos_gen_total"],
            np.nan,
        )

        summary = summary.merge(
            fuel_kpis[
                [
                    "Date_UTC",
                    "Respondent_Code",
                    "Renewable_Share_Pct",
                    "Zero_Carbon_Share_Pct",
                    "VRE_Share_Pct",
                    "Est_Carbon_Intensity_lb_MWh",
                ]
            ],
            on=["Date_UTC", "Respondent_Code"],
            how="left",
        )

        # Long-format Daily_Fuel_Mix tab
        fuel_mix_daily = (
            f.groupby(["Date_UTC", "respondent", "Fuel_Category"], as_index=False)
            .agg(Generation_MWh=("value", "sum"))
            .rename(columns={"respondent": "Respondent_Code"})
        )
        fuel_mix_daily["pos_bucket"] = fuel_mix_daily["Generation_MWh"].clip(lower=0.0)
        bucket_totals = (
            fuel_mix_daily.groupby(["Date_UTC", "Respondent_Code"], as_index=False)["pos_bucket"]
            .sum()
            .rename(columns={"pos_bucket": "Total_Pos_Gen"})
        )
        fuel_mix_daily = fuel_mix_daily.merge(bucket_totals, on=["Date_UTC", "Respondent_Code"], how="left")
        fuel_mix_daily["Share_of_Positive_Gen_Pct"] = np.where(
            fuel_mix_daily["Total_Pos_Gen"] > 0,
            fuel_mix_daily["pos_bucket"] / fuel_mix_daily["Total_Pos_Gen"] * 100.0,
            np.nan,
        )
        fuel_mix_daily = fuel_mix_daily[
            ["Date_UTC", "Respondent_Code", "Fuel_Category", "Generation_MWh", "Share_of_Positive_Gen_Pct"]
        ]

    # Final column ordering and clean rounding
    summary_cols = [
        "Date_UTC",
        "Respondent_Code",
        "Hours_Reported",
        "Demand_MWh",
        "Forecast_Demand_MWh",
        "Peak_Demand_MW",
        "Min_Demand_MW",
        "Net_Gen_MWh",
        "Total_Interchange_MWh",
        "Load_Factor",
        "Peak_to_Trough_Ratio",
        "Forecast_Bias_Pct",
        "Forecast_MAPE_Pct",
        "Renewable_Share_Pct",
        "Zero_Carbon_Share_Pct",
        "VRE_Share_Pct",
        "Max_1Hr_Net_Load_Ramp_MW",
        "Max_3Hr_Net_Load_Ramp_MW",
        "Net_Import_Export_Pct",
        "Est_Carbon_Intensity_lb_MWh",
    ]
    summary = summary[summary_cols]
    for col in summary.columns:
        if col not in ("Date_UTC", "Respondent_Code", "Hours_Reported"):
            summary[col] = summary[col].round(2)
    summary["Load_Factor"] = summary["Load_Factor"].round(4)

    if not fuel_mix_daily.empty:
        fuel_mix_daily["Generation_MWh"] = fuel_mix_daily["Generation_MWh"].round(2)
        fuel_mix_daily["Share_of_Positive_Gen_Pct"] = fuel_mix_daily["Share_of_Positive_Gen_Pct"].round(2)

    # Hourly breakdown table (one row per hour per grid)
    hourly_grid = pd.DataFrame(
        {
            "Timestamp_UTC": reg_piv["period_dt"].dt.strftime("%Y-%m-%d %H:%M:%S"),
            "Date_UTC": reg_piv["Date_UTC"],
            "Hour_UTC": reg_piv["period_dt"].dt.hour,
            "Respondent_Code": reg_piv["respondent"],
            "Demand_MWh": reg_piv["D"],
            "Forecast_Demand_MWh": reg_piv["DF"],
            "Net_Gen_MWh": reg_piv["NG"],
            "Total_Interchange_MWh": reg_piv["TI"],
            "Solar_MWh": reg_piv["Solar_MWh"],
            "Wind_MWh": reg_piv["Wind_MWh"],
            "Net_Load_MW": reg_piv["Net_Load_MW"],
            "Forecast_Error_Pct": np.where(
                (reg_piv["DF"].notna()) & (reg_piv["DF"] > 0) & (reg_piv["D"].notna()),
                (reg_piv["D"] - reg_piv["DF"]) / reg_piv["DF"] * 100.0,
                np.nan,
            ),
        }
    )
    for col in [
        "Demand_MWh",
        "Forecast_Demand_MWh",
        "Net_Gen_MWh",
        "Total_Interchange_MWh",
        "Solar_MWh",
        "Wind_MWh",
        "Net_Load_MW",
        "Forecast_Error_Pct",
    ]:
        hourly_grid[col] = hourly_grid[col].round(2)

    return summary, fuel_mix_daily, hourly_grid


# ==============================================================================
# GOOGLE SHEETS CLIENT & SAFE UPSERT LOGIC
# ==============================================================================
def _parse_sheet_id(raw_value: str) -> str:
    """Accept either a raw Spreadsheet ID or a full Google Sheets URL."""
    match = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", raw_value)
    return match.group(1) if match else raw_value.strip()


def get_gspread_client() -> gspread.Client:
    """Authenticate using GOOGLE_CREDS_JSON (GitHub Actions) or GOOGLE_CREDS_FILE (local)."""
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds_json_str = os.getenv("GOOGLE_CREDS_JSON", "").strip()
    if creds_json_str:
        info = json.loads(creds_json_str)
        creds = Credentials.from_service_account_info(info, scopes=scopes)
    else:
        creds_file = os.getenv("GOOGLE_CREDS_FILE", "service_account.json").strip() or "service_account.json"
        creds_path = Path(creds_file)
        if not creds_path.is_absolute() and not creds_path.exists():
            creds_path = PROJECT_DIR / creds_path
        if not creds_path.is_file():
            raise FileNotFoundError(f"Service account JSON not found at: {creds_path}")
        creds = Credentials.from_service_account_file(str(creds_path), scopes=scopes)
    return gspread.authorize(creds)


def df_to_sheet_rows(df: pd.DataFrame) -> list[list]:
    """Convert DataFrame to JSON-safe 2D list for Google Sheets (no NaN/inf)."""
    clean = df.astype(object)
    clean = clean.mask(clean.isin([np.inf, -np.inf]), "")
    clean = clean.where(pd.notnull(clean), "")
    return [clean.columns.tolist()] + clean.values.tolist()


def upsert_worksheet(
    spreadsheet: gspread.Spreadsheet,
    tab_name: str,
    new_df: pd.DataFrame,
    key_cols: list[str],
    overwrite_all: bool = False,
    retention_cutoff: str | None = None,
) -> None:
    """Create or update a Google Sheets tab, upserting rows on key_cols."""
    if new_df.empty:
        print(f"Skipping {tab_name}: no new rows.")
        return

    try:
        ws = spreadsheet.worksheet(tab_name)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(
            title=tab_name,
            rows=max(1000, len(new_df) + 10),
            cols=len(new_df.columns),
        )

    if overwrite_all:
        combined = new_df.copy()
    else:
        existing_values = ws.get_all_values()
        if len(existing_values) > 1:
            existing_df = pd.DataFrame(existing_values[1:], columns=existing_values[0])
            for col, fmt in [("Date_UTC", "%Y-%m-%d"), ("Timestamp_UTC", "%Y-%m-%d %H:%M:%S")]:
                if col in existing_df.columns:
                    parsed = pd.to_datetime(existing_df[col], errors="coerce")
                    existing_df[col] = np.where(
                        parsed.notna(),
                        parsed.dt.strftime(fmt),
                        existing_df[col].astype(str),
                    )
            # Drop keys present in new_df so revised rows cleanly replace old rows
            new_keys = set(zip(*(new_df[c].astype(str) for c in key_cols)))
            mask_keep = [
                tuple(row) not in new_keys
                for row in zip(*(existing_df[c].astype(str) for c in key_cols))
            ]
            kept_df = existing_df[mask_keep]
            combined = pd.concat([kept_df, new_df], ignore_index=True) if not kept_df.empty else new_df.copy()
        else:
            combined = new_df.copy()

    if retention_cutoff and "Date_UTC" in combined.columns:
        combined = combined[combined["Date_UTC"].astype(str) >= retention_cutoff]

    combined = combined.sort_values(key_cols).reset_index(drop=True)
    rows = df_to_sheet_rows(combined)

    # Resize worksheet cleanly and write in safe chunks to avoid API payload limits
    ws.clear()
    ws.resize(rows=len(rows), cols=len(rows[0]))
    chunk_size = 20000
    for start_idx in range(0, len(rows), chunk_size):
        chunk = rows[start_idx : start_idx + chunk_size]
        start_row_num = start_idx + 1
        ws.update(values=chunk, range_name=f"A{start_row_num}", value_input_option="USER_ENTERED")
        time.sleep(1.0)

    print(f"Updated '{tab_name}': {len(combined):,} total rows ({len(new_df):,} upserted).")


# ==============================================================================
# PIPELINE RUNNER (DAILY SYNC OR CHUNKED BACKFILL)
# ==============================================================================
def run_pipeline(
    mode: str,
    start_date_str: str | None,
    lookback_days: int,
    hourly_days: int = DEFAULT_HOURLY_DAYS,
    overwrite_all: bool = False,
) -> None:
    api_key = os.environ["EIA_API_KEY"].strip()
    sheet_id = _parse_sheet_id(os.environ["GOOGLE_SHEET_ID"])
    fuel_sheet_id = _parse_sheet_id(os.getenv("GOOGLE_FUEL_SHEET_ID", "").strip() or sheet_id)
    hourly_sheet_id = _parse_sheet_id(os.getenv("GOOGLE_HOURLY_SHEET_ID", "").strip() or sheet_id)

    today_utc = datetime.now(timezone.utc).date()
    end_date = today_utc - timedelta(days=1)  # Stop at yesterday UTC (complete day)
    hourly_cutoff = (end_date - timedelta(days=hourly_days - 1)).strftime("%Y-%m-%d")

    if mode == "backfill":
        if not start_date_str:
            raise ValueError("Backfill mode requires --start YYYY-MM-DD (e.g., 2018-07-01).")
        start_date = datetime.strptime(start_date_str, "%Y-%m-%d").date()
        chunk_days = 90
    else:
        start_date = end_date - timedelta(days=lookback_days - 1)
        chunk_days = lookback_days

    all_summaries, all_fuels, all_hourly = [], [], []
    cursor = start_date

    while cursor <= end_date:
        chunk_end = min(cursor + timedelta(days=chunk_days - 1), end_date)
        # Pull 1 extra prior day so 1-hr and 3-hr net load ramps work across midnight boundaries
        fetch_start = (cursor - timedelta(days=1)).strftime("%Y-%m-%dT00")
        fetch_end = chunk_end.strftime("%Y-%m-%dT23")
        print(f"Fetching EIA-930 window: {cursor} to {chunk_end}...")

        reg_df = fetch_eia_paginated("region-data", api_key, fetch_start, fetch_end, {"respondent": EIA_REGIONS})
        fuel_df = fetch_eia_paginated("fuel-type-data", api_key, fetch_start, fetch_end, {"respondent": EIA_REGIONS})

        summary_chunk, fuel_chunk, hourly_chunk = build_grid_tables(reg_df, fuel_df)
        cursor_str = cursor.strftime("%Y-%m-%d")
        if not summary_chunk.empty:
            all_summaries.append(summary_chunk[summary_chunk["Date_UTC"] >= cursor_str])
        if not fuel_chunk.empty:
            all_fuels.append(fuel_chunk[fuel_chunk["Date_UTC"] >= cursor_str])
        if not hourly_chunk.empty:
            hourly_keep = hourly_chunk[
                (hourly_chunk["Date_UTC"] >= cursor_str) & (hourly_chunk["Date_UTC"] >= hourly_cutoff)
            ]
            if not hourly_keep.empty:
                all_hourly.append(hourly_keep)

        cursor = chunk_end + timedelta(days=1)
        time.sleep(0.5)

    final_summary = pd.concat(all_summaries, ignore_index=True) if all_summaries else pd.DataFrame()
    final_fuel = pd.concat(all_fuels, ignore_index=True) if all_fuels else pd.DataFrame()
    final_hourly = pd.concat(all_hourly, ignore_index=True) if all_hourly else pd.DataFrame()

    client = get_gspread_client()
    sheets_by_id: dict[str, gspread.Spreadsheet] = {}
    for sid in {sheet_id, fuel_sheet_id, hourly_sheet_id}:
        sheets_by_id[sid] = client.open_by_key(sid)
    overwrite = overwrite_all or (mode == "backfill")

    upsert_worksheet(
        sheets_by_id[sheet_id],
        TAB_SUMMARY,
        final_summary,
        ["Date_UTC", "Respondent_Code"],
        overwrite_all=overwrite,
    )
    upsert_worksheet(
        sheets_by_id[fuel_sheet_id],
        TAB_FUEL_MIX,
        final_fuel,
        ["Date_UTC", "Respondent_Code", "Fuel_Category"],
        overwrite_all=overwrite,
    )
    upsert_worksheet(
        sheets_by_id[hourly_sheet_id],
        TAB_HOURLY,
        final_hourly,
        ["Timestamp_UTC", "Respondent_Code"],
        overwrite_all=overwrite,
        retention_cutoff=hourly_cutoff,
    )
    print("Pipeline completed successfully.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="EIA-930 Electric Grid Monitor ETL")
    parser.add_argument("--mode", choices=["daily", "backfill"], default="daily")
    parser.add_argument("--start", type=str, default=None, help="Backfill start date (YYYY-MM-DD)")
    parser.add_argument("--lookback-days", type=int, default=14, help="Rolling window for daily mode")
    parser.add_argument("--hourly-days", type=int, default=DEFAULT_HOURLY_DAYS, help="Rolling days to retain in hourly tabs")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing rows instead of upserting")
    args = parser.parse_args()
    run_pipeline(
        mode=args.mode,
        start_date_str=args.start,
        lookback_days=args.lookback_days,
        hourly_days=args.hourly_days,
        overwrite_all=args.overwrite,
    )
