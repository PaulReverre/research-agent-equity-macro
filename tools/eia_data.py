"""
eia_data.py — U.S. Energy Information Administration (EIA) API v2.

Free API with registration: https://www.eia.gov/opendata/register.php
Secret Manager secret name:  eia-api-key
Environment variable:        EIA_API_KEY

EIA data is essential for:
  - Commodity macro research (oil, natural gas prices)
  - Energy sector equity analysis (upstream, midstream, utilities)
  - Inflationary impulse from energy (feeds CPI energy component)
  - Supply/demand balance assessment

Key data series:
  Petroleum:
    PET.WCRSTUS1.W   — US crude oil inventories (million barrels, weekly)
    PET.RWTC.W       — WTI crude oil spot price ($/barrel, weekly)
    PET.DGASUSGULF.W — US Gulf Coast gasoline price ($/gallon)

  Natural Gas:
    NG.NW2_EPG0_SWO_R48_BCF.W  — US working natural gas storage (BCF, weekly)
    NG.RNGWHHD.D               — Henry Hub natural gas spot price ($/MMBtu, daily)

  Electricity (useful for data-center / AI energy cost research):
    ELEC.PRICE.US-ALL.M        — US average retail electricity price (cents/kWh)
"""

import json
import datetime
import urllib.request
import urllib.error
import urllib.parse
from typing import Optional

_EIA_BASE_V2 = "https://api.eia.gov/v2"


def _eia_get(path: str, params: dict) -> dict:
    """GET request to EIA API v2. Returns parsed JSON."""
    import os
    key = os.environ.get("EIA_API_KEY") or None
    try:
        from tools.http_client import get_api_key as _gak
        key = _gak("EIA_API_KEY", "eia-api-key", required=False) or key
    except Exception:
        pass

    if not key:
        return {
            "error": (
                "EIA_API_KEY not configured. "
                "Register free at eia.gov/opendata/register.php, then add to "
                "Secret Manager as 'eia-api-key'."
            )
        }

    params["api_key"] = key
    qs  = urllib.parse.urlencode(params, doseq=True)
    url = f"{_EIA_BASE_V2}{path}?{qs}"

    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "fin-research-agent/1.0"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return {"error": f"EIA HTTP {e.code}: {path}"}
    except urllib.error.URLError as e:
        return {"error": f"EIA unreachable: {e}"}
    except Exception as e:
        return {"error": f"EIA parse error: {e}"}


def _extract_eia_series(raw: dict, value_key: str = "value") -> list[dict]:
    """Parse EIA v2 response into a list of {period, value} dicts (chronological)."""
    data = raw.get("response", {}).get("data", [])
    if not data:
        return []

    points = []
    for row in data:
        period = row.get("period", "")
        try:
            val = float(row.get(value_key, row.get("value", "")))
        except (TypeError, ValueError):
            val = None
        points.append({"period": period, "value": val})

    # EIA returns newest-first; reverse for chronological
    return list(reversed(points))


def get_eia_petroleum_snapshot() -> dict:
    """
    Fetch key US petroleum market data: crude inventory and WTI spot price.

    Weekly data. Useful for:
      - Assessing crude supply/demand balance
      - Contextualising oil price moves in macro and energy sector reports
      - Inventory draw/build as a leading indicator of refining margins

    Returns:
        Dictionary with crude oil inventories and WTI spot price, including
        the most recent reading, prior week, and WoW change.
    """
    results = {}

    # Crude oil inventories (weekly)
    inv_raw = _eia_get(
        "/petroleum/sum/sndw/data/",
        {
            "frequency":    "weekly",
            "data[0]":      "value",
            "facets[series][]": "WCRSTUS1",
            "sort[0][column]": "period",
            "sort[0][direction]": "desc",
            "offset":       0,
            "length":       12,    # last 12 weeks
        },
    )
    if "error" not in inv_raw:
        inv_points = _extract_eia_series(inv_raw)
        results["crude_inventory_mmbbl"] = {
            "label":    "US Crude Oil Inventories (million barrels)",
            "latest":   inv_points[-1]["value"] if inv_points else None,
            "period":   inv_points[-1]["period"] if inv_points else None,
            "prior":    inv_points[-2]["value"] if len(inv_points) > 1 else None,
            "wow_change": round(
                inv_points[-1]["value"] - inv_points[-2]["value"], 2
            ) if len(inv_points) > 1 and inv_points[-1]["value"] and inv_points[-2]["value"] else None,
            "history_12w": inv_points,
        }
    else:
        results["crude_inventory_mmbbl"] = {"error": inv_raw["error"]}

    # WTI spot price (weekly)
    wti_raw = _eia_get(
        "/petroleum/pri/spt/data/",
        {
            "frequency":    "weekly",
            "data[0]":      "value",
            "facets[series][]": "RWTC",
            "sort[0][column]": "period",
            "sort[0][direction]": "desc",
            "offset":       0,
            "length":       52,    # last year of weekly data
        },
    )
    if "error" not in wti_raw:
        wti_points = _extract_eia_series(wti_raw)
        results["wti_spot_usd_bbl"] = {
            "label":    "WTI Crude Oil Spot Price ($/barrel)",
            "latest":   wti_points[-1]["value"] if wti_points else None,
            "period":   wti_points[-1]["period"] if wti_points else None,
            "history_52w": wti_points,
        }
    else:
        results["wti_spot_usd_bbl"] = {"error": wti_raw["error"]}

    return {
        "fetched_date": datetime.date.today().isoformat(),
        "source":       "EIA API v2 /petroleum",
        "data":         results,
    }


def get_eia_natural_gas_storage() -> dict:
    """
    Fetch US natural gas working storage (weekly) and Henry Hub spot price.

    Storage vs 5-year average is the primary signal for natural gas supply
    tightness. Used in macro reports for energy inflation and utility sector analysis.

    Returns:
        Dictionary with storage level, 5-year average comparison, and HH price.
    """
    results = {}

    # Natural gas storage (weekly)
    stor_raw = _eia_get(
        "/natural-gas/stor/sum/data/",
        {
            "frequency":    "weekly",
            "data[0]":      "value",
            "facets[process][]": "I",     # working gas in underground storage
            "facets[duoarea][]": "NUS",   # US total
            "sort[0][column]": "period",
            "sort[0][direction]": "desc",
            "offset":       0,
            "length":       52,
        },
    )
    if "error" not in stor_raw:
        stor_points = _extract_eia_series(stor_raw)
        latest_val  = stor_points[-1]["value"] if stor_points else None
        prior_val   = stor_points[-2]["value"] if len(stor_points) > 1 else None
        results["ng_storage_bcf"] = {
            "label":       "US Natural Gas Working Storage (BCF)",
            "latest":      latest_val,
            "period":      stor_points[-1]["period"] if stor_points else None,
            "wow_change":  round(latest_val - prior_val, 1) if (latest_val and prior_val) else None,
            "history_52w": stor_points,
        }
    else:
        results["ng_storage_bcf"] = {"error": stor_raw["error"]}

    # Henry Hub spot price (monthly — daily is premium)
    hh_raw = _eia_get(
        "/natural-gas/pri/sum/data/",
        {
            "frequency":    "monthly",
            "data[0]":      "value",
            "facets[duoarea][]": "NUS",
            "facets[process][]": "PU3",   # Henry Hub wellhead
            "sort[0][column]": "period",
            "sort[0][direction]": "desc",
            "offset":       0,
            "length":       24,
        },
    )
    if "error" not in hh_raw:
        hh_points = _extract_eia_series(hh_raw)
        results["henry_hub_usd_mmbtu"] = {
            "label":    "Henry Hub Natural Gas Price ($/MMBtu, monthly)",
            "latest":   hh_points[-1]["value"] if hh_points else None,
            "period":   hh_points[-1]["period"] if hh_points else None,
            "history_24m": hh_points,
        }
    else:
        results["henry_hub_usd_mmbtu"] = {"error": hh_raw["error"]}

    return {
        "fetched_date": datetime.date.today().isoformat(),
        "source":       "EIA API v2 /natural-gas",
        "data":         results,
    }


def get_eia_energy_prices_summary() -> dict:
    """
    Fetch a consolidated snapshot of key US energy prices for macro context.

    Combines petroleum and natural gas price data into one compact response
    suitable for the macro report's energy section or commodity analysis.

    Returns:
        Compact summary dict with latest prices for WTI, Henry Hub, and
        retail gasoline for macro report context.
    """
    petroleum = get_eia_petroleum_snapshot()
    natgas    = get_eia_natural_gas_storage()

    summary = {}

    # WTI
    wti = petroleum.get("data", {}).get("wti_spot_usd_bbl", {})
    if "error" not in wti:
        summary["wti_crude_usd_bbl"] = {
            "value":  wti.get("latest"),
            "period": wti.get("period"),
        }

    # Henry Hub
    hh = natgas.get("data", {}).get("henry_hub_usd_mmbtu", {})
    if "error" not in hh:
        summary["henry_hub_usd_mmbtu"] = {
            "value":  hh.get("latest"),
            "period": hh.get("period"),
        }

    # NG storage
    stor = natgas.get("data", {}).get("ng_storage_bcf", {})
    if "error" not in stor:
        summary["ng_storage_bcf"] = {
            "value":      stor.get("latest"),
            "wow_change": stor.get("wow_change"),
            "period":     stor.get("period"),
        }

    return {
        "fetched_date": datetime.date.today().isoformat(),
        "source":       "EIA API v2",
        "energy_prices": summary,
    }
