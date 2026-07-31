"""
boc_data.py — Bank of Canada macro data via the free Valet API.

Base URL: https://www.bankofcanada.ca/valet/
Docs:     https://www.bankofcanada.ca/valet/docs
No API key required. Series used (live-verified 2026-06):
  V39079    — Target for the overnight rate (policy rate)
  FXUSDCAD  — USD/CAD daily average (CAD per 1 USD)
  FXEURCAD  — EUR/CAD daily average (CAD per 1 EUR)
  FXGBPCAD  — GBP/CAD daily average (CAD per 1 GBP)

All functions are synchronous (called via loop.run_in_executor from async code)
and never raise — failures return an error dict.
"""

import datetime
import json
import urllib.request

from tools.http_client import handle_api_errors

_BOC_BASE = "https://www.bankofcanada.ca/valet"
_POLICY_RATE_SERIES = "V39079"
_FX_SERIES = ["FXUSDCAD", "FXEURCAD", "FXGBPCAD"]


def _boc_get_observations(series: str, recent: int = 12) -> dict:
    """GET /observations/{series}/json?recent=N. Raises on failure (callers
    are wrapped in @handle_api_errors)."""
    url = f"{_BOC_BASE}/observations/{series}/json?recent={recent}"
    req = urllib.request.Request(url, headers={"User-Agent": "FinResearchAgent/1.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def _parse_observations(data: dict, series_ids: list[str]) -> dict[str, list]:
    """Flatten Valet observations into {series_id: [{date, value}, ...]} (newest first)."""
    parsed: dict[str, list] = {sid: [] for sid in series_ids}
    for obs in data.get("observations", []):
        date = obs.get("d")
        for sid in series_ids:
            point = obs.get(sid)
            if date and isinstance(point, dict) and point.get("v") is not None:
                try:
                    parsed[sid].append({"date": date, "value": float(point["v"])})
                except (ValueError, TypeError):
                    pass
    for sid in series_ids:
        parsed[sid].sort(key=lambda p: p["date"], reverse=True)
    return parsed


@handle_api_errors("BoC get_boc_policy_rate")
def get_boc_policy_rate() -> dict:
    """
    Fetch the Bank of Canada target overnight rate — last 12 observations.

    Returns:
        Dict with the current policy rate, observation history, and metadata.
    """
    data = _boc_get_observations(_POLICY_RATE_SERIES, recent=12)
    series = _parse_observations(data, [_POLICY_RATE_SERIES])[_POLICY_RATE_SERIES]
    latest = series[0] if series else None
    return {
        "fetched_date": datetime.date.today().isoformat(),
        "source": "Bank of Canada Valet API — V39079 (target for the overnight rate)",
        "current_rate_percent": latest["value"] if latest else None,
        "as_of_date": latest["date"] if latest else None,
        "observations": series,
        "count": len(series),
    }


@handle_api_errors("BoC get_cad_fx_rates")
def get_cad_fx_rates() -> dict:
    """
    Fetch CAD exchange rates vs USD, EUR, and GBP from the BoC Valet API.

    Note on orientation: BoC quotes CAD per 1 unit of foreign currency
    (e.g., FXUSDCAD = 1.37 means 1 USD = 1.37 CAD).

    Returns:
        Dict with per-pair latest rate and recent history (last 12 observations).
    """
    data = _boc_get_observations(",".join(_FX_SERIES), recent=12)
    parsed = _parse_observations(data, _FX_SERIES)

    pairs = {}
    for sid in _FX_SERIES:
        series = parsed[sid]
        latest = series[0] if series else None
        label = f"{sid[2:5]}/CAD"  # FXUSDCAD -> USD/CAD
        pairs[label] = {
            "latest": latest["value"] if latest else None,
            "as_of_date": latest["date"] if latest else None,
            "recent_observations": series,
            "orientation": f"CAD per 1 {sid[2:5]}",
        }

    return {
        "fetched_date": datetime.date.today().isoformat(),
        "source": "Bank of Canada Valet API — daily average FX rates",
        "pairs": pairs,
    }


def get_boc_macro_snapshot() -> dict:
    """
    Combined Bank of Canada snapshot: policy rate + CAD FX rates.

    Used by the equity pipeline as the "boc_snapshot" structured-data section
    for Canadian tickers. Each sub-fetch fails independently — a partial
    snapshot is still returned. Never raises.

    TODO(parallelism, LOW): the two sub-fetches run sequentially inside one
    executor thread. Valet supports comma-separated series in one request —
    V39079 and the FX series could be combined into a single GET if this
    becomes the slow tail of the Canadian gather.
    """
    return {
        "fetched_date": datetime.date.today().isoformat(),
        "source": "Bank of Canada Valet API (free, keyless)",
        "policy_rate": get_boc_policy_rate(),
        "cad_fx_rates": get_cad_fx_rates(),
        "note": (
            "BoC overnight target rate (last 12 observations) and CAD/USD, "
            "CAD/EUR, CAD/GBP daily-average rates. Rates are CAD per 1 unit "
            "of foreign currency."
        ),
    }
