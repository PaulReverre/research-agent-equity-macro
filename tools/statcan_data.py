"""
statcan_data.py — Statistics Canada macro data via the free Web Data Service (WDS).

WDS REST API base: https://www150.statcan.gc.ca/t1/wds/rest/
Docs:              https://www.statcan.gc.ca/en/developers/wds
(The /t1/tbl1/en/dtbl/ URL is the CSV table-download interface; the WDS REST
API below is the documented JSON endpoint and is used instead.)

No API key required. Vectors used (live-verified 2026-06):
  v41690973 — CPI, all-items, Canada, 2002=100, monthly      (table 18-10-0004-01)
  v2062815  — Unemployment rate, Canada, SA, monthly          (table 14-10-0287-01,
              the current LFS table; successor of 14-10-0017-01)
  v62305752 — GDP at market prices, expenditure-based, chained 2017 $,
              SAAR, quarterly                                 (table 36-10-0104-01)

All functions are synchronous (called via loop.run_in_executor from async code)
and never raise — failures return an error dict.
"""

import datetime
import json
import urllib.request

from tools.http_client import handle_api_errors

_WDS_BASE = "https://www150.statcan.gc.ca/t1/wds/rest"

_CPI_VECTOR          = 41690973
_UNEMPLOYMENT_VECTOR = 2062815
_GDP_VECTOR          = 62305752


def _wds_get_vector(vector_id: int, latest_n: int = 12) -> list:
    """
    POST /getDataFromVectorsAndLatestNPeriods for a single vector.

    Returns the list of {date, value} data points, newest first.
    Raises on HTTP/parse failure (callers are wrapped in @handle_api_errors).
    """
    url = f"{_WDS_BASE}/getDataFromVectorsAndLatestNPeriods"
    body = json.dumps([{"vectorId": vector_id, "latestN": latest_n}]).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "User-Agent": "FinResearchAgent/1.0"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode())

    if not isinstance(data, list) or not data or data[0].get("status") != "SUCCESS":
        raise ValueError(f"StatCan WDS returned non-success for vector v{vector_id}: "
                         f"{str(data)[:200]}")

    points = data[0].get("object", {}).get("vectorDataPoint", [])
    parsed = [
        {"date": p.get("refPer"), "value": p.get("value")}
        for p in points
        if p.get("refPer") and p.get("value") is not None
    ]
    parsed.sort(key=lambda p: p["date"], reverse=True)
    return parsed


def _vector_summary(points: list) -> dict:
    """Latest value, prior reading, and YoY-ago value from a newest-first series."""
    latest = points[0] if points else None
    prior = points[1] if len(points) > 1 else None
    year_ago = points[12] if len(points) > 12 else (points[-1] if points else None)
    return {
        "latest_value": latest["value"] if latest else None,
        "latest_period": latest["date"] if latest else None,
        "prior_value": prior["value"] if prior else None,
        "year_ago_value": year_ago["value"] if year_ago else None,
        "observations": points,
        "count": len(points),
    }


@handle_api_errors("StatCan get_canada_cpi")
def get_canada_cpi() -> dict:
    """
    Fetch Canadian CPI all-items (2002=100), most recent 12 months.

    Source: table 18-10-0004-01, vector v41690973.
    """
    points = _wds_get_vector(_CPI_VECTOR, latest_n=13)  # 13 -> enables YoY calc
    summary = _vector_summary(points)
    latest, year_ago = summary["latest_value"], summary["year_ago_value"]
    yoy = (
        round((latest / year_ago - 1) * 100, 2)
        if latest and year_ago else None
    )
    return {
        "fetched_date": datetime.date.today().isoformat(),
        "source": "Statistics Canada WDS — CPI all-items, 2002=100 (table 18-10-0004-01, v41690973)",
        "cpi_yoy_percent": yoy,
        **summary,
    }


@handle_api_errors("StatCan get_canada_unemployment")
def get_canada_unemployment() -> dict:
    """
    Fetch the Canadian unemployment rate (Labour Force Survey, seasonally
    adjusted), most recent 12 months.

    Source: table 14-10-0287-01 (current LFS table; successor of 14-10-0017-01),
    vector v2062815.
    """
    points = _wds_get_vector(_UNEMPLOYMENT_VECTOR, latest_n=12)
    return {
        "fetched_date": datetime.date.today().isoformat(),
        "source": "Statistics Canada WDS — LFS unemployment rate, SA (table 14-10-0287-01, v2062815)",
        "unit": "percent",
        **_vector_summary(points),
    }


@handle_api_errors("StatCan get_canada_gdp")
def get_canada_gdp() -> dict:
    """
    Fetch Canadian GDP by expenditure (market prices, chained 2017 dollars,
    seasonally adjusted at annual rates), most recent 8 quarters.

    Source: table 36-10-0104-01, vector v62305752. Values are in millions of
    chained 2017 CAD.
    """
    points = _wds_get_vector(_GDP_VECTOR, latest_n=8)
    summary = _vector_summary(points)
    latest, prior = summary["latest_value"], summary["prior_value"]
    qoq = (
        round((latest / prior - 1) * 100, 2)
        if latest and prior else None
    )
    return {
        "fetched_date": datetime.date.today().isoformat(),
        "source": "Statistics Canada WDS — GDP at market prices, chained 2017 $, SAAR (table 36-10-0104-01, v62305752)",
        "unit": "millions of chained 2017 CAD, annualized",
        "gdp_qoq_percent": qoq,
        **summary,
    }


def get_statcan_macro_snapshot() -> dict:
    """
    Combined Statistics Canada snapshot: CPI + unemployment + GDP.

    Used by the equity pipeline as the "statcan_snapshot" structured-data
    section for Canadian tickers. Each sub-fetch fails independently — a
    partial snapshot is still returned. Never raises.

    TODO(parallelism, LOW): the three vector fetches run sequentially inside
    one executor thread (~1-3s each; the pipeline allows 40s). If this becomes
    the slow tail of the Canadian gather, batch all three vectorIds into a
    single getDataFromVectorsAndLatestNPeriods POST (the API accepts a list).
    """
    return {
        "fetched_date": datetime.date.today().isoformat(),
        "source": "Statistics Canada Web Data Service (free, keyless)",
        "cpi": get_canada_cpi(),
        "unemployment": get_canada_unemployment(),
        "gdp": get_canada_gdp(),
        "note": (
            "Canadian CPI all-items (12m + YoY), LFS unemployment rate (12m), "
            "and quarterly expenditure-based GDP (8 quarters, chained 2017 CAD)."
        ),
    }
