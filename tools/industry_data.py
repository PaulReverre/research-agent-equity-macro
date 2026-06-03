"""
industry_data.py — Industry and sector context data from FMP and Finnhub.

Provides structured industry-level context for the Industry Research Agent:
  - Peer company list (same sector/industry)
  - Sector-level price performance vs S&P 500
  - Industry financial benchmarks (median P/E, margins, growth)
  - Company profile metadata (SIC, sector, industry description)

All endpoints use the existing FMP and Finnhub API keys — no new credentials required.
"""

import datetime
from typing import Optional

from tools.http_client import get_api_key, api_get_with_auth, handle_api_errors
from tools.fmp_data import _fmp_get, _fmp_get_v4


# ── Industry Peers ─────────────────────────────────────────────────────────────

@handle_api_errors("FMP get_industry_peers_fmp")
def get_industry_peers_fmp(ticker: str) -> dict:
    """
    Fetch the list of industry peers for a ticker from FMP.

    Peers are companies in the same sector/industry with similar business models.
    Used by the Industry Research Agent to:
      1. Identify the competitive set for industry-level analysis
      2. Provide context on how industry dynamics affect peer companies
      3. Benchmark valuation multiples across the industry

    Args:
        ticker: Stock ticker symbol (e.g., "HOOD", "AAPL").

    Returns:
        Dictionary with:
          - ticker: the input ticker
          - peers: list of peer ticker symbols
          - count: number of peers found
    """
    data = _fmp_get(f"/stock/peers", {"symbol": ticker.upper()})

    peers = []
    if isinstance(data, list) and data:
        # FMP returns a list with one dict containing a peersList
        first = data[0] if isinstance(data[0], dict) else {}
        peers = first.get("peersList", [])
    elif isinstance(data, dict):
        peers = data.get("peersList", [])

    return {
        "ticker":       ticker.upper(),
        "fetched_date": datetime.date.today().isoformat(),
        "source":       "FMP /stock/peers",
        "peers":        peers[:20],  # cap at 20 to avoid context bloat
        "count":        len(peers),
        "note": (
            "Use these tickers to frame the competitive landscape and identify "
            "industry-level trends affecting the peer group."
        ),
    }


# ── Sector Performance ─────────────────────────────────────────────────────────

@handle_api_errors("FMP get_sector_performance_fmp")
def get_sector_performance_fmp() -> dict:
    """
    Fetch current sector performance data across all 11 GICS sectors.

    Returns the day's percentage change for each sector relative to the S&P 500.
    Useful for identifying which sectors are in or out of favour and providing
    macro/sector rotation context in industry research.

    Returns:
        Dictionary with:
          - sectors: list of dicts with sector name and % change
          - date: today's date
          - best/worst performer of the day
    """
    data = _fmp_get("/sector-performance", {})

    sectors = []
    if isinstance(data, list):
        for item in data:
            name   = item.get("sector", "")
            change = item.get("changesPercentage", item.get("changePercentage", ""))
            try:
                pct = float(str(change).replace("%", "").strip())
            except (ValueError, TypeError):
                pct = None
            sectors.append({"sector": name, "change_pct": pct})

    # Sort by performance (best to worst)
    sectors_sorted = sorted(
        [s for s in sectors if s["change_pct"] is not None],
        key=lambda x: x["change_pct"],
        reverse=True,
    )
    sectors_no_data = [s for s in sectors if s["change_pct"] is None]

    best  = sectors_sorted[0]  if sectors_sorted else None
    worst = sectors_sorted[-1] if sectors_sorted else None

    return {
        "fetched_date":   datetime.date.today().isoformat(),
        "source":         "FMP /sector-performance",
        "sectors":        sectors_sorted + sectors_no_data,
        "best_sector":    best,
        "worst_sector":   worst,
        "note": (
            "Daily % change by GICS sector. Use to assess sector rotation flows "
            "and whether the target company's sector is currently in or out of favour."
        ),
    }


# ── Industry Financial Benchmarks ─────────────────────────────────────────────

@handle_api_errors("FMP get_industry_benchmarks_fmp")
def get_industry_benchmarks_fmp(ticker: str) -> dict:
    """
    Fetch industry-level P/E ratio and financial benchmarks from FMP.

    Provides the median valuation multiples and financial metrics for the
    industry group the target company belongs to. Used to contextualise the
    company's valuation versus industry norms.

    Args:
        ticker: Stock ticker symbol.

    Returns:
        Dictionary with industry P/E snapshot and the company's sector/industry.
    """
    # Step 1: Get company profile to determine sector and exchange
    profile_data = _fmp_get(f"/profile/{ticker.upper()}", {})
    if not isinstance(profile_data, list) or not profile_data:
        return {
            "ticker":  ticker,
            "error":   "Could not fetch company profile from FMP",
            "source":  "FMP /profile",
        }

    profile  = profile_data[0]
    sector   = profile.get("sector", "")
    industry = profile.get("industry", "")
    exchange = profile.get("exchangeShortName", "NASDAQ")

    # Step 2: Fetch sector/industry P/E snapshot
    industry_pe = _fmp_get_v4(
        "/industry_price_earning_ratio",
        {"date": datetime.date.today().isoformat(), "exchange": exchange},
    )

    # Filter to the target company's industry
    industry_match = None
    sector_match   = None
    if isinstance(industry_pe, list):
        for item in industry_pe:
            item_industry = item.get("industry", "")
            item_sector   = item.get("sector",   "")
            if industry and industry.lower() in item_industry.lower():
                industry_match = item
            if sector and sector.lower() in item_sector.lower() and not sector_match:
                sector_match = item

    return {
        "ticker":           ticker.upper(),
        "fetched_date":     datetime.date.today().isoformat(),
        "source":           "FMP /profile + /v4/industry_price_earning_ratio",
        "company_sector":   sector,
        "company_industry": industry,
        "company_description": profile.get("description", "")[:500],  # cap for token efficiency
        "company_ceo":      profile.get("ceo", ""),
        "company_employees": profile.get("fullTimeEmployees"),
        "company_founded":  profile.get("ipoDate", ""),
        "industry_pe_snapshot": industry_match,
        "sector_pe_snapshot":   sector_match,
        "note": (
            "P/E snapshot represents the median for companies in the same "
            "industry/sector on the given exchange. Use to contextualise the "
            "target company's valuation vs industry norms."
        ),
    }
