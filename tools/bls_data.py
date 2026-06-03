"""
bls_data.py — U.S. Bureau of Labor Statistics (BLS) public API.

Free API: https://www.bls.gov/developers/
  - Without key: 10 years of data, 25 series/query, 25 queries/day
  - With key:    20 years of data, 50 series/query, 500 queries/day

API key registration (free): https://data.bls.gov/registrationEngine/
Secret Manager secret name:  bls-api-key
Environment variable:        BLS_API_KEY

Key series IDs used in this module:
  JOLTS (Job Openings and Labor Turnover Survey):
    JTS000000000000000JOR  Job openings rate (total)
    JTS000000000000000HIR  Hire rate (total)
    JTS000000000000000QUR  Quits rate (total) — "Great Resignation" signal

  Employment Situation:
    CES0000000001           Total nonfarm payrolls (monthly change)
    LNS14000000             Unemployment rate (U-3)
    LNS13327709             U-6 underemployment rate

  Wages:
    CES0500000003           Average hourly earnings, private sector
    CES0500000008           Average weekly hours, private sector

  CPI (Consumer Price Index):
    CUUR0000SA0             CPI-U all items (headline)
    CUSR0000SA0L1E          CPI-U less food and energy (core)
    CUUR0000SAH1            CPI-U shelter
    CUUR0000SACE            CPI-U energy
    CUUR0000SAF11           CPI-U food at home

  PPI (Producer Price Index):
    WPU00000000             PPI all commodities (final demand)
    WPUFD4111               PPI final demand
"""

import json
import datetime
import urllib.request
import urllib.error
from typing import Optional

_BLS_BASE = "https://api.bls.gov/publicAPI/v2/timeseries/data/"

# Well-known series presets for common macro use-cases
SERIES_PRESETS = {
    "jolts":       ["JTS000000000000000JOR", "JTS000000000000000HIR", "JTS000000000000000QUR"],
    "employment":  ["CES0000000001", "LNS14000000", "LNS13327709"],
    "wages":       ["CES0500000003", "CES0500000008"],
    "cpi_detail":  ["CUUR0000SA0", "CUSR0000SA0L1E", "CUUR0000SAH1", "CUUR0000SACE", "CUUR0000SAF11"],
    "ppi":         ["WPU00000000", "WPUFD4111"],
}

# Human-readable labels for common series IDs
SERIES_LABELS = {
    "JTS000000000000000JOR": "JOLTS Job Openings Rate (%)",
    "JTS000000000000000HIR": "JOLTS Hire Rate (%)",
    "JTS000000000000000QUR": "JOLTS Quits Rate (%)",
    "CES0000000001":         "Total Nonfarm Payrolls (000s, monthly change)",
    "LNS14000000":           "Unemployment Rate U-3 (%)",
    "LNS13327709":           "Underemployment Rate U-6 (%)",
    "CES0500000003":         "Average Hourly Earnings, Private Sector ($/hr)",
    "CES0500000008":         "Average Weekly Hours, Private Sector",
    "CUUR0000SA0":           "CPI-U All Items (index)",
    "CUSR0000SA0L1E":        "CPI-U Core (ex food & energy, index)",
    "CUUR0000SAH1":          "CPI-U Shelter (index)",
    "CUUR0000SACE":          "CPI-U Energy (index)",
    "CUUR0000SAF11":         "CPI-U Food at Home (index)",
    "WPU00000000":           "PPI All Commodities (index)",
    "WPUFD4111":             "PPI Final Demand (index)",
}


def _bls_post(series_ids: list[str], start_year: str, end_year: str) -> dict:
    """POST request to BLS API v2. Returns parsed JSON."""
    import os
    key = os.environ.get("BLS_API_KEY") or None
    try:
        from tools.http_client import get_api_key as _gak
        key = _gak("BLS_API_KEY", "bls-api-key", required=False) or key
    except Exception:
        pass

    payload = {
        "seriesid":   series_ids,
        "startyear":  str(start_year),
        "endyear":    str(end_year),
        "calculations": True,
    }
    if key:
        payload["registrationkey"] = key

    data_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        _BLS_BASE,
        data=data_bytes,
        headers={
            "Content-Type": "application/json",
            "User-Agent":   "fin-research-agent/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read())
    except urllib.error.URLError as e:
        return {"status": "REQUEST_FAILED", "message": str(e)}
    except Exception as e:
        return {"status": "REQUEST_FAILED", "message": str(e)}


def _parse_bls_series(raw_series: dict) -> dict:
    """Convert a BLS series response into a compact, analysis-ready dict."""
    sid      = raw_series.get("seriesID", "")
    label    = SERIES_LABELS.get(sid, sid)
    raw_data = raw_series.get("data", [])

    # BLS returns data newest-first; reverse to chronological
    points = []
    for pt in reversed(raw_data):
        period = pt.get("periodName", "")
        year   = pt.get("year", "")
        val    = pt.get("value", "")
        try:
            val = float(val)
        except (ValueError, TypeError):
            val = None
        points.append({"period": f"{period} {year}".strip(), "value": val})

    latest      = next((p["value"] for p in reversed(points) if p["value"] is not None), None)
    prev        = next((p["value"] for p in reversed(points[:-1]) if p["value"] is not None), None)
    mom_change  = round(latest - prev, 3) if (latest is not None and prev is not None) else None

    return {
        "series_id":   sid,
        "label":       label,
        "latest":      latest,
        "prev":        prev,
        "mom_change":  mom_change,
        "history":     points[-24:],  # last 24 periods (2 years)
    }


def get_bls_series(
    series_ids: list[str],
    years_back: int = 3,
) -> dict:
    """
    Fetch one or more BLS data series.

    Args:
        series_ids: List of BLS series IDs (see SERIES_PRESETS for common ones).
                    Maximum 25 without a key, 50 with key.
        years_back: How many years of history to fetch (default 3).

    Returns:
        Dictionary keyed by series ID with latest value, change, and 24-period history.
        Also includes a "summary" list for quick table rendering.
    """
    now        = datetime.date.today()
    end_year   = str(now.year)
    start_year = str(now.year - years_back)

    raw = _bls_post(series_ids[:50], start_year, end_year)

    if raw.get("status") != "REQUEST_SUCCEEDED":
        return {
            "error":   raw.get("message", "BLS API request failed"),
            "status":  raw.get("status"),
            "source":  "BLS API v2",
        }

    result  = {}
    summary = []
    for raw_series in raw.get("Results", {}).get("series", []):
        parsed = _parse_bls_series(raw_series)
        sid    = parsed["series_id"]
        result[sid] = parsed
        summary.append({
            "series":      parsed["label"],
            "latest":      parsed["latest"],
            "prev":        parsed["prev"],
            "mom_change":  parsed["mom_change"],
        })

    return {
        "fetched_date": now.isoformat(),
        "source":       "BLS Public API v2",
        "period":       f"{start_year}–{end_year}",
        "series":       result,
        "summary_table": summary,
    }


def get_bls_labor_snapshot() -> dict:
    """
    Fetch a concise US labor market snapshot: payrolls, unemployment, wages, JOLTS.

    Covers the key metrics most cited in macro research and Fed communications.
    Equivalent to reading the monthly Employment Situation and JOLTS reports.

    Returns:
        Structured dict with employment, wages, and JOLTS data ready to table.
    """
    all_ids = (
        SERIES_PRESETS["employment"] +
        SERIES_PRESETS["wages"] +
        SERIES_PRESETS["jolts"]
    )
    return get_bls_series(all_ids, years_back=2)


def get_bls_inflation_detail() -> dict:
    """
    Fetch CPI component breakdown and PPI data.

    Returns shelter, energy, food, and core CPI separately — more granular
    than the FRED headline CPI series. Essential for inflation decomposition
    in macro reports (which components are driving headline readings).

    Returns:
        Structured dict with CPI components and PPI.
    """
    all_ids = SERIES_PRESETS["cpi_detail"] + SERIES_PRESETS["ppi"]
    return get_bls_series(all_ids, years_back=3)
