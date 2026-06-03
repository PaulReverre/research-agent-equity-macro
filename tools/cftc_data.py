"""
cftc_data.py — CFTC Commitments of Traders (COT) report data.

Free, no API key required.
Uses the CFTC Public Reporting Environment Socrata API:
  https://publicreporting.cftc.gov/

Two datasets:
  Traders in Financial Futures (TFF): gpe5-46if
    — Shows Dealer, Asset Manager, Leveraged Funds (hedge funds/CTAs), and Other positioning
    — Best dataset for: equity index futures, bond futures, FX futures, VIX

  COT Legacy Combined (Futures + Options): jun7-fc8e
    — Shows Commercial vs Non-Commercial (speculative) split
    — Best dataset for: commodities (oil, gold, grains), some FX

Key concept:
  "Leveraged Funds" (TFF) ≈ "Non-Commercial" (Legacy) ≈ hedge funds, CTAs, speculators
  Net position = Long − Short
  Positive net → speculators net long (bullish bias)
  Negative net → speculators net short (bearish bias)

  Contrarian signal: extreme positioning (large net long/short vs historical) often
  precedes reversals. "Crowded longs" = potential squeeze downward; "record shorts" = squeeze fuel.
"""

import json
import datetime
import urllib.request
import urllib.error
import urllib.parse
from typing import Optional

_SOCRATA_BASE = "https://publicreporting.cftc.gov/resource"
_TFF_DATASET  = "gpe5-46if"   # Traders in Financial Futures
_LEG_DATASET  = "jun7-fc8e"   # Legacy COT Combined


def _socrata_get(dataset: str, params: dict) -> list[dict]:
    """GET request to CFTC Socrata API. Returns list of row dicts."""
    qs  = urllib.parse.urlencode(params)
    url = f"{_SOCRATA_BASE}/{dataset}.json?{qs}"
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "fin-research-agent/1.0"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except urllib.error.URLError as e:
        return [{"_error": f"CFTC Socrata unreachable: {e}"}]
    except Exception as e:
        return [{"_error": f"CFTC Socrata error: {e}"}]


def _safe_int(val) -> Optional[int]:
    try:
        return int(float(str(val).replace(",", "")))
    except (TypeError, ValueError):
        return None


def _safe_float(val) -> Optional[float]:
    try:
        return float(str(val).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _parse_tff_row(row: dict, label: str) -> dict:
    """
    Parse a Traders in Financial Futures row into a compact analysis-ready dict.
    Key category: Leveraged Funds = hedge funds, CTAs (the speculative community).
    """
    lev_long   = _safe_int(row.get("lev_money_positions_long"))
    lev_short  = _safe_int(row.get("lev_money_positions_short"))
    am_long    = _safe_int(row.get("asset_mgr_positions_long"))
    am_short   = _safe_int(row.get("asset_mgr_positions_short"))
    open_int   = _safe_int(row.get("open_interest_all"))
    report_dt  = (row.get("report_date_as_yyyy_mm_dd", "") or "")[:10]

    net_lev    = (lev_long - lev_short) if (lev_long is not None and lev_short is not None) else None
    net_am     = (am_long - am_short)   if (am_long  is not None and am_short  is not None) else None

    net_lev_pct_oi = round(net_lev / open_int * 100, 1) if (net_lev is not None and open_int) else None

    wow_lev   = _safe_int(row.get("change_in_lev_money_long"))
    wow_short = _safe_int(row.get("change_in_lev_money_short"))
    wow_net   = (wow_lev - wow_short) if (wow_lev is not None and wow_short is not None) else None

    return {
        "label":             label,
        "market":            row.get("market_and_exchange_names", "").strip(),
        "report_date":       report_dt,
        "open_interest":     open_int,
        # Leveraged Funds (speculative community)
        "lev_funds_long":    lev_long,
        "lev_funds_short":   lev_short,
        "lev_funds_net":     net_lev,
        "lev_funds_net_pct_oi": net_lev_pct_oi,
        "lev_funds_wow_change": wow_net,
        # Asset Managers (institutional long-only)
        "asset_mgr_long":    am_long,
        "asset_mgr_short":   am_short,
        "asset_mgr_net":     net_am,
        "bias": (
            "Net Long"  if net_lev and net_lev > 0
            else "Net Short" if net_lev and net_lev < 0
            else "Neutral"
        ),
    }


def _parse_legacy_row(row: dict, label: str) -> dict:
    """Parse a Legacy COT row into compact dict. Uses Non-Commercial = speculative."""
    nc_long   = _safe_int(row.get("noncommercial_positions_long_all"))
    nc_short  = _safe_int(row.get("noncommercial_positions_short_all"))
    open_int  = _safe_int(row.get("open_interest_all"))
    report_dt = (row.get("report_date_as_yyyy_mm_dd", "") or "")[:10]

    net       = (nc_long - nc_short) if (nc_long is not None and nc_short is not None) else None
    net_pct   = round(net / open_int * 100, 1) if (net is not None and open_int) else None

    return {
        "label":             label,
        "market":            row.get("market_and_exchange_names", "").strip(),
        "report_date":       report_dt,
        "open_interest":     open_int,
        "spec_long":         nc_long,
        "spec_short":        nc_short,
        "spec_net":          net,
        "spec_net_pct_oi":   net_pct,
        "bias": (
            "Net Long"  if net and net > 0
            else "Net Short" if net and net < 0
            else "Neutral"
        ),
    }


# ── Market definitions ─────────────────────────────────────────────────────────

# (dataset, market_name_fragment, display_label)
_FINANCIAL_MARKETS = [
    (_TFF_DATASET, "E-MINI S&P 500 STOCK INDEX",        "S&P 500 E-Mini"),
    (_TFF_DATASET, "E-MINI NASDAQ-100",                 "Nasdaq-100 E-Mini"),
    (_TFF_DATASET, "10-YEAR U.S. TREASURY NOTES",       "10Y T-Note"),
    (_TFF_DATASET, "U.S. TREASURY BONDS",               "30Y T-Bond"),
    (_TFF_DATASET, "2-YEAR U.S. TREASURY NOTES",        "2Y T-Note"),
    (_TFF_DATASET, "EURO FX",                           "EUR/USD"),
    (_TFF_DATASET, "JAPANESE YEN",                      "JPY/USD"),
    (_TFF_DATASET, "U.S. DOLLAR INDEX",                 "USD Index"),
    (_TFF_DATASET, "VIX",                               "VIX Futures"),
]

_COMMODITY_MARKETS = [
    (_LEG_DATASET, "CRUDE OIL, LIGHT SWEET",            "WTI Crude Oil"),
    (_LEG_DATASET, "HENRY HUB NATURAL GAS",             "Natural Gas"),
    (_LEG_DATASET, "GOLD",                              "Gold"),
    (_LEG_DATASET, "SILVER",                            "Silver"),
    (_LEG_DATASET, "COPPER",                            "Copper"),
]


def _fetch_market(dataset: str, fragment: str, label: str) -> Optional[dict]:
    """Fetch the most recent COT row for one market via Socrata query."""
    where = f"market_and_exchange_names like '%25{urllib.parse.quote(fragment)}%25'"
    rows  = _socrata_get(dataset, {
        "$limit": 1,
        "$where": f"market_and_exchange_names like '{fragment}'",
        "$order": "report_date_as_yyyy_mm_dd DESC",
    })

    if not rows or "_error" in rows[0]:
        # Try broader match
        rows = _socrata_get(dataset, {
            "$limit": 1,
            "$q":     fragment.split()[0],  # first word of fragment
            "$order": "report_date_as_yyyy_mm_dd DESC",
        })

    if not rows or "_error" in rows[0]:
        return {"label": label, "error": rows[0].get("_error", "Not found") if rows else "No data"}

    # Filter to correct market in case broad match returned wrong one
    fragment_upper = fragment.upper()
    match = next(
        (r for r in rows if fragment_upper in r.get("market_and_exchange_names", "").upper()),
        rows[0],
    )

    if dataset == _TFF_DATASET:
        return _parse_tff_row(match, label)
    else:
        return _parse_legacy_row(match, label)


def get_cot_financial_futures() -> dict:
    """
    Fetch the most recent COT positioning for key financial futures.

    Covers: S&P 500 E-Mini, Nasdaq-100, 10Y T-Note, 30Y T-Bond, 2Y T-Note,
    EUR/USD, JPY/USD, USD Index, and VIX futures.

    Uses the "Traders in Financial Futures" (TFF) dataset, which separates
    Leveraged Funds (hedge funds, CTAs) from Asset Managers (pension funds).

    Returns:
        Dict with per-market net leveraged fund positioning and a summary table.
    """
    result  = {}
    summary = []

    for dataset, fragment, label in _FINANCIAL_MARKETS:
        parsed = _fetch_market(dataset, fragment, label)
        if parsed:
            key = label.replace(" ", "_").replace("/", "_")
            result[key] = parsed
            if "error" not in parsed:
                summary.append({
                    "market":     label,
                    "net_pos":    parsed.get("lev_funds_net"),
                    "net_pct_oi": parsed.get("lev_funds_net_pct_oi"),
                    "wow_change": parsed.get("lev_funds_wow_change"),
                    "bias":       parsed.get("bias"),
                    "as_of":      parsed.get("report_date"),
                })

    return {
        "fetched_date":  datetime.date.today().isoformat(),
        "source":        "CFTC Traders in Financial Futures (Socrata gpe5-46if)",
        "metric":        "Leveraged Funds Net Position (Hedge Funds + CTAs)",
        "markets":       result,
        "summary_table": summary,
        "interpretation": (
            "Leveraged Funds net > 0 → speculative community net long. "
            "net_pct_oi > +15% or < -15% = historically crowded positioning. "
            "wow_change = week-over-week net position change."
        ),
    }


def get_cot_commodity_futures() -> dict:
    """
    Fetch the most recent COT positioning for key commodity futures.

    Covers: WTI Crude Oil, Natural Gas, Gold, Silver, Copper.
    Uses the Legacy COT dataset (Non-Commercial = speculative positioning).

    Returns:
        Dict with per-commodity net speculative positioning and summary table.
    """
    result  = {}
    summary = []

    for dataset, fragment, label in _COMMODITY_MARKETS:
        parsed = _fetch_market(dataset, fragment, label)
        if parsed:
            key = label.replace(" ", "_")
            result[key] = parsed
            if "error" not in parsed:
                summary.append({
                    "commodity":  label,
                    "net_pos":    parsed.get("spec_net"),
                    "net_pct_oi": parsed.get("spec_net_pct_oi"),
                    "bias":       parsed.get("bias"),
                    "as_of":      parsed.get("report_date"),
                })

    return {
        "fetched_date":  datetime.date.today().isoformat(),
        "source":        "CFTC Legacy COT Combined (Socrata jun7-fc8e)",
        "metric":        "Non-Commercial Net Position (Speculative)",
        "commodities":   result,
        "summary_table": summary,
    }
