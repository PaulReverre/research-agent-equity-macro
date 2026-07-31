"""
sedar_data.py — Canadian regulatory filings (SEDAR+ replaces SEC EDGAR for CA stocks).

SEDAR+ (sedarplus.ca) has no public REST API — it is a JavaScript application
with undocumented internal endpoints. Strategy, in order:

  1. SEC EDGAR foreign-private-issuer filings (40-F, 20-F, 6-K). Most TSX
     large caps are NYSE cross-listed and file with the SEC too — verified for
     CNQ, TD, BNS, SU. This reuses the existing rate-limited EDGAR client.
  2. Fallback: return a SEDAR+ issuer-search URL the analyst agents can open
     via web search. No scrape is attempted (TODO below).

CAUTION — ticker collisions: the EDGAR lookup uses the company's US ticker.
Some TSX names trade under a different US symbol (CN Rail is CNR on TSX but
CNI on NYSE; EDGAR's "CNR" is Core Natural Resources, a US coal company).
When EDGAR resolves a ticker, the entity name is returned so agents can
sanity-check it against the company under analysis.

All functions are synchronous (called via loop.run_in_executor from async code)
and never raise — failures return an error dict.
"""

import datetime
import logging
import urllib.parse

logger = logging.getLogger("finresearch.sedar")

# Foreign-private-issuer forms filed with the SEC by cross-listed Canadian issuers
_FPI_FORM_TYPES = ["40-F", "20-F", "6-K"]

_SEDAR_SEARCH_BASE = "https://www.sedarplus.ca/csa-party/records/document.html"


def _sedar_fallback(base_ticker: str, reason: str) -> dict:
    """Build the graceful SEDAR+ pointer result used when EDGAR has nothing."""
    # TODO(sedar): SEDAR+ has no public REST API. If a documented endpoint or a
    # stable POST search becomes available, implement a real AIF/MD&A filing
    # fetch here. Scraping the current JS app is brittle, so we return a search
    # URL that the web-search-capable agents can follow instead.
    search_url = (
        f"{_SEDAR_SEARCH_BASE}?{urllib.parse.urlencode({'queryText': base_ticker})}"
    )
    return {
        "ticker": base_ticker,
        "fetched_date": datetime.date.today().isoformat(),
        "source": "SEDAR+ (sedarplus.ca) — search pointer only",
        "filings_found": [],
        "count": 0,
        "sedar_search_url": search_url,
        "note": (
            f"{reason} SEDAR+ exposes no public API; use web search or the "
            f"sedar_search_url above to locate recent AIF, MD&A, and financial "
            f"statement filings for this issuer."
        ),
    }


def get_sedar_recent_filings(ticker: str) -> dict:
    """
    Fetch recent Canadian regulatory filings for a TSX/TSXV-listed company.

    Tries SEC EDGAR foreign-private-issuer forms (40-F annual report, 20-F,
    6-K material updates) first — these exist for NYSE cross-listed Canadian
    issuers and are the closest EDGAR equivalent of the SEDAR+ AIF/MD&A set.
    Falls back to a SEDAR+ search pointer when EDGAR has no coverage.

    Args:
        ticker: Canadian ticker, with or without exchange suffix
                (e.g., "CNQ.TO", "CNQ", "XYZ.V")

    Returns:
        Dict with recent filing titles, dates, and URLs (EDGAR path), or a
        SEDAR+ search-pointer dict. Never raises — returns an error/fallback
        dict on any failure.
    """
    base = (ticker or "").strip().upper()
    for suffix in (".TO", ".V"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    if not base:
        return {"error": "empty ticker passed to get_sedar_recent_filings",
                "source": "sedar_data"}

    # Step 1 — SEC EDGAR foreign-private-issuer filings (uses the existing
    # rate-limited client; cross-listed issuers use their US ticker, which for
    # most large caps matches the TSX symbol).
    try:
        from tools.sec_filings import get_recent_filings
        edgar = get_recent_filings(base, form_types=_FPI_FORM_TYPES)
        if not isinstance(edgar, dict):
            edgar = {}
        if edgar.get("error"):
            return _sedar_fallback(base, f"SEC EDGAR lookup failed ({edgar['error']}).")
        filings = edgar.get("filings_found", [])
        if filings:
            return {
                "ticker": ticker,
                "edgar_ticker": base,
                "cik": edgar.get("cik"),
                "fetched_date": datetime.date.today().isoformat(),
                "source": "SEC EDGAR foreign private issuer forms (40-F/20-F/6-K)",
                "filings_found": filings,
                "count": len(filings),
                "note": (
                    "Cross-listed Canadian issuer — these SEC filings mirror the "
                    "SEDAR+ AIF/MD&A content. Verify the EDGAR entity name matches "
                    "the company under analysis (US ticker collisions exist, e.g. "
                    "CN Rail is CNI on EDGAR, not CNR)."
                ),
            }
        reason = "No 40-F/20-F/6-K filings found on SEC EDGAR for this ticker."
    except Exception as e:
        logger.warning("EDGAR FPI lookup failed for %s: %s", base, e)
        reason = f"SEC EDGAR lookup failed ({e})."

    # Step 2 — SEDAR+ pointer fallback
    return _sedar_fallback(base, reason)
