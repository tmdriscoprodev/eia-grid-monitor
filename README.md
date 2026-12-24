# U.S. Electric Grid Monitor (`eia-grid-monitor`)

End-to-end, zero-cost data pipeline and Tableau Public backend tracking **daily operations, fuel mix, and hourly demand** across **100% of the mainland U.S. (Lower 48)** using the EIA Open Data API v2 (`electricity/rto`).

---

## Architecture

```text
EIA Open Data API v2 (EIA-930)
        │
        ▼
  grid_etl.py  ◄── GitHub Actions (.github/workflows/daily_grid_sync.yml, daily 10:00 UTC)
        │
        ├──► Google Sheet 1: EIA-930_US_Electric_Grid_Lookup  (Daily_Grid_Summary + EIA_Regions_Lookup)
        ├──► Google Sheet 2: EIA_Daily_Fuel_Mix               (Daily_Fuel_Mix + EIA_Regions_Lookup)
        └──► Google Sheet 3: EIA_Hourly_Grid_Detail           (Hourly_Grid_Detail + EIA_Regions_Lookup)
                                                                      │
                                                                      ▼
                                                        Tableau Public (24-hr Google Drive auto-refresh)
```

> **Why 3 Google Sheets?** Google Drive caps `.xlsx` API exports (used by Tableau's Google Drive connector) at **10 MB**. Splitting the 3 data tables across separate Sheets keeps every workbook well under 10 MB while preserving full `2019–present` daily history and a rolling 365-day hourly window.

---

## Coverage: 13 Mainland U.S. EIA Regions

The pipeline pulls the 13 non-overlapping EIA-930 geographic regions (whose demand sums cleanly to `US48` with zero double-counting):

| Code | Region Name | Interconnection |
| :--- | :--- | :--- |
| `CAL` | California | Western |
| `CAR` | Carolinas | Eastern |
| `CENT` | Central | Eastern |
| `FLA` | Florida | Eastern |
| `MIDA` | Mid-Atlantic | Eastern |
| `MIDW` | Midwest | Eastern |
| `NE` | New England | Eastern |
| `NW` | Northwest | Western |
| `NY` | New York | Eastern |
| `SE` | Southeast | Eastern |
| `SW` | Southwest | Western |
| `TEN` | Tennessee | Eastern |
| `TEX` | Texas | ERCOT |

---

## Google Sheets Data Tabs

- **`Daily_Grid_Summary`** (`2019-01-01` → present, grows daily):
  `Date_UTC`, `Respondent_Code`, `Hours_Reported`, `Demand_MWh`, `Forecast_Demand_MWh`, `Peak_Demand_MW`, `Min_Demand_MW`, `Net_Gen_MWh`, `Total_Interchange_MWh`, `Load_Factor`, `Peak_to_Trough_Ratio`, `Forecast_Bias_Pct`, `Forecast_MAPE_Pct`, `Renewable_Share_Pct`, `Zero_Carbon_Share_Pct`, `VRE_Share_Pct`, `Max_1Hr_Net_Load_Ramp_MW`, `Max_3Hr_Net_Load_Ramp_MW`, `Net_Import_Export_Pct`, `Est_Carbon_Intensity_lb_MWh`
- **`Daily_Fuel_Mix`** (`2019-01-01` → present, grows daily):
  `Date_UTC`, `Respondent_Code`, `Fuel_Category` (`Natural Gas`, `Coal`, `Nuclear`, `Hydro`, `Solar`, `Wind`, `Other / Storage`), `Generation_MWh`, `Share_of_Positive_Gen_Pct`
- **`Hourly_Grid_Detail`** (rolling 365 days by default):
  `Timestamp_UTC`, `Date_UTC`, `Hour_UTC`, `Respondent_Code`, `Demand_MWh`, `Forecast_Demand_MWh`, `Net_Gen_MWh`, `Total_Interchange_MWh`, `Solar_MWh`, `Wind_MWh`, `Net_Load_MW`, `Forecast_Error_Pct`
- **`EIA_Regions_Lookup`** (static 13-row coordinate & metadata table included in each Sheet)

---

## Local Setup & CLI Usage

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and fill in your `EIA_API_KEY`, Google Sheet IDs, and path to `service_account.json` (both `.env` and `service_account.json` are excluded by `.gitignore`).
3. Run the ETL:
   ```bash
   # Daily 14-day rolling upsert (used by GitHub Actions)
   python3 grid_etl.py --mode daily --lookback-days 14

   # One-time historical backfill (90-day chunks; EIA-930 13-region history starts 2019-01-01)
   python3 grid_etl.py --mode backfill --start 2019-01-01

   # Optional flags
   python3 grid_etl.py --mode daily --lookback-days 14 --hourly-days 365 --overwrite
   ```

---

## GitHub Actions Automation

`.github/workflows/daily_grid_sync.yml` runs daily at **10:00 UTC** (`workflow_dispatch` is also enabled for manual runs) using these repository secrets (**Settings → Secrets and variables → Actions**):

- `EIA_API_KEY`
- `GOOGLE_SHEET_ID` *(Summary Sheet ID)*
- `GOOGLE_FUEL_SHEET_ID` *(Fuel Mix Sheet ID)*
- `GOOGLE_HOURLY_SHEET_ID` *(Hourly Detail Sheet ID)*
- `GOOGLE_CREDS_JSON` *(Full contents of `service_account.json`)*

---

## Tableau Public Modeling Notes

1. **Two Google Drive Data Sources** (keeps daily and hourly granularities separate):
   - **Daily (`Daily Grid & Fuel Mix`):** `Daily_Grid_Summary` related to `EIA_Regions_Lookup` (`Respondent_Code`) and `Daily_Fuel_Mix` (`Date_UTC` + `Respondent_Code`). Filter `Hours Reported = 24`.
   - **Hourly (`Hourly_Grid_Detail+`):** `Hourly_Grid_Detail` related to `EIA_Regions_Lookup` (`Respondent_Code`).
2. **Useful Tableau Calculated Fields:**
   - **Daily:** `Demand GWh` (`[Demand MWh] / 1000`), `Fossil Share Pct` (`100 - [Zero Carbon Share Pct]`), `Est CO2 Tons` (`([Net Gen MWh] * [Est Carbon Intensity lb MWh]) / 2000`).
   - **Hourly (Central Time with DST):**
     ```text
     IF [Timestamp UTC] >= DATEADD('hour', 8, DATETIME(DATEADD('day', (8 - DATEPART('weekday', MAKEDATE(YEAR([Timestamp UTC]), 3, 1))) % 7 + 7, MAKEDATE(YEAR([Timestamp UTC]), 3, 1))))
     AND [Timestamp UTC] < DATEADD('hour', 7, DATETIME(DATEADD('day', (8 - DATEPART('weekday', MAKEDATE(YEAR([Timestamp UTC]), 11, 1))) % 7, MAKEDATE(YEAR([Timestamp UTC]), 11, 1))))
     THEN DATEADD('hour', -5, [Timestamp UTC])
     ELSE DATEADD('hour', -6, [Timestamp UTC])
     END
     ```
   - **Rolling 1-Year Parameter Defaults (`Value when workbook opens`):**
     - `Default Start Date`: `{ DATE(DATEADD('year', -1, TODAY())) }` (or `MAX([Date UTC])`)
     - `Default End Date`: `{ MAX([Date UTC]) }` (or `{ TODAY() }`)
