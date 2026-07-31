"""
ticker_utils.py — Exchange detection and per-API ticker normalization.

Adds TSX / TSX Venture (Canadian) support. Each upstream API spells Canadian
tickers differently:

  Finnhub / FMP:   "CNQ.TO" (TSX), "XYZ.V" (TSXV)
  Alpha Vantage:   "CNQ.TRT" (TSX), "XYZ.TRV" (TSXV)
  Polygon.io:      US-only — Canadian tickers are NOT covered. polygon_ticker is
                   None for Canadian names so callers skip Polygon entirely
                   (a plain "CNR" on Polygon is Core Natural Resources (US),
                   not CN Rail — silent wrong-company data).
  OpenFIGI:        plain ticker + exchCode "CT" (TSX) / "CV" (TSXV) / "US"

All functions are synchronous (called via loop.run_in_executor from async code)
and never raise — detect_exchange() always returns a usable dict.

See api_coverage_canada.md for the full coverage audit.
"""

from __future__ import annotations

import logging

logger = logging.getLogger("finresearch.ticker_utils")

# Curated fallback for plain tickers that are well-known TSX-primary names.
# Only consulted when the US-listing lookups (Polygon, Finnhub) fail or are
# unavailable (e.g., missing API keys). Cross-listed names like TD/CNQ/SU
# resolve as US via the lookups first, which is intentional: the US listing
# has full API coverage. Keep this list short and unambiguous.
_KNOWN_CANADIAN_TICKERS: dict[str, str] = {
    # ticker -> exchange
    "RY": "TSX", "TD": "TSX", "BNS": "TSX", "BMO": "TSX", "CM": "TSX",
    "CNQ": "TSX", "SU": "TSX", "CNR": "TSX", "CP": "TSX", "ENB": "TSX",
    "TRP": "TSX", "BCE": "TSX", "T": "TSX", "SHOP": "TSX", "ATD": "TSX",
    "WCN": "TSX", "MFC": "TSX", "SLF": "TSX", "NTR": "TSX", "FTS": "TSX",
}

_US_EXCHANGE_MAP = {
    "XNYS": "NYSE", "XNAS": "NASDAQ", "XASE": "NYSE AMERICAN",
    "BATS": "CBOE BZX", "ARCX": "NYSE ARCA",
}


def _formats_for(base: str, exchange: str) -> dict:
    """Build the per-API ticker format dict for a base symbol on an exchange."""
    if exchange == "TSX":
        return {
            "exchange": "TSX",
            "is_canadian": True,
            "base_ticker": base,
            "finnhub_ticker": f"{base}.TO",
            "fmp_ticker": f"{base}.TO",
            "av_ticker": f"{base}.TRT",
            "polygon_ticker": None,  # Polygon does not cover TSX — skip
            "openfigi_exch_code": "CT",
        }
    if exchange == "TSXV":
        return {
            "exchange": "TSXV",
            "is_canadian": True,
            "base_ticker": base,
            "finnhub_ticker": f"{base}.V",
            "fmp_ticker": f"{base}.V",
            "av_ticker": f"{base}.TRV",
            "polygon_ticker": None,  # Polygon does not cover TSXV — skip
            "openfigi_exch_code": "CV",
        }
    return {
        "exchange": exchange,  # NYSE / NASDAQ / ... / UNKNOWN-US
        "is_canadian": False,
        "base_ticker": base,
        "finnhub_ticker": base,
        "fmp_ticker": base,
        "av_ticker": base,
        "polygon_ticker": base,
        "openfigi_exch_code": "US",
    }


def _lookup_us_exchange(ticker: str) -> str | None:
    """
    Try to confirm a plain ticker as a US listing via Polygon, then Finnhub.

    The Polygon ticker-details call is cached for the container lifetime
    (tools/polygon_data.py), so the main data gather reuses this lookup's
    result instead of re-fetching.
    TODO(duplicate-calls, LOW): when Polygon is unavailable, the Finnhub
    /quote+/profile2 fallback here duplicates the gather's price_finnhub call
    (2 extra calls of the 60/min budget). Acceptable; revisit if Finnhub rate
    limits are ever hit.

    Returns an exchange name ("NYSE", "NASDAQ", ...) if the ticker resolves on
    a US exchange, else None. Never raises — lookup failures (missing keys,
    network errors) return None so callers fall through to the next rule.
    """
    try:
        from tools.polygon_data import get_ticker_details_polygon
        details = get_ticker_details_polygon(ticker)
        results = details.get("results") if isinstance(details, dict) else None
        if isinstance(results, dict) and results.get("locale") == "us":
            mic = results.get("primary_exchange", "")
            return _US_EXCHANGE_MAP.get(mic, mic or "UNKNOWN-US")
    except Exception as e:
        logger.debug("Polygon exchange lookup failed for %s: %s", ticker, e)

    try:
        from tools.finnhub_data import get_quote_finnhub
        quote = get_quote_finnhub(ticker)
        if isinstance(quote, dict) and quote.get("name") and not quote.get("error"):
            exch = (quote.get("exchange") or "").upper()
            if "NASDAQ" in exch:
                return "NASDAQ"
            if "NEW YORK" in exch or "NYSE" in exch:
                return "NYSE"
            if exch:
                return exch
    except Exception as e:
        logger.debug("Finnhub exchange lookup failed for %s: %s", ticker, e)

    return None


def _probe_tsx_listing(base: str) -> bool:
    """
    Last-resort probe: does "{base}.TO" return a real quote on Finnhub?

    Returns False on any failure (missing key, network error, empty profile)
    so an unreachable Finnhub never misclassifies a ticker as Canadian.
    """
    try:
        from tools.finnhub_data import get_quote_finnhub
        quote = get_quote_finnhub(f"{base}.TO")
        return bool(
            isinstance(quote, dict)
            and not quote.get("error")
            and (quote.get("name") or quote.get("current_price"))
        )
    except Exception as e:
        logger.debug("Finnhub .TO probe failed for %s: %s", base, e)
        return False


def detect_exchange(ticker: str) -> dict:
    """
    Detect whether a ticker is US- or Canadian-listed and return the correct
    spelling for each downstream API.

    Rules (in order):
      1. ".TO" suffix -> TSX; ".V" suffix -> TSXV (explicit, no lookup needed).
      2. Plain ticker -> Polygon, then Finnhub lookup. A resolved US listing
         wins (cross-listed names like TD/CNQ get full US API coverage).
      3. Known-Canadian fallback list (used when lookups are unavailable).
      4. Finnhub "{ticker}.TO" probe.
      5. Default: treat as US (UNKNOWN-US) — every API gets the plain ticker.

    Returns (never raises):
        {
          "exchange":           "TSX" | "TSXV" | "NYSE" | "NASDAQ" | ... | "UNKNOWN-US",
          "is_canadian":        bool,
          "base_ticker":        ticker without exchange suffix,
          "finnhub_ticker":     e.g. "CNQ.TO",
          "fmp_ticker":         e.g. "CNQ.TO",
          "av_ticker":          e.g. "CNQ.TRT",
          "polygon_ticker":     None for Canadian (Polygon is US-only),
          "openfigi_exch_code": "CT" | "CV" | "US",
        }
    """
    raw = (ticker or "").strip().upper()
    if not raw:
        return _formats_for("", "UNKNOWN-US")

    # Rule 1 — explicit Canadian suffix
    if raw.endswith(".TO"):
        return _formats_for(raw[:-3], "TSX")
    if raw.endswith(".V"):
        return _formats_for(raw[:-2], "TSXV")

    # Tickers with any other suffix (e.g. "BRK.B") are passed through as US.
    if "." in raw:
        return _formats_for(raw, "UNKNOWN-US")

    # Rule 2 — plain ticker: try to resolve a US listing first
    us_exchange = _lookup_us_exchange(raw)
    if us_exchange:
        return _formats_for(raw, us_exchange)

    # Rule 3 — known Canadian large caps (covers the no-API-keys case)
    if raw in _KNOWN_CANADIAN_TICKERS:
        return _formats_for(raw, _KNOWN_CANADIAN_TICKERS[raw])

    # Rule 4 — probe a .TO listing
    if _probe_tsx_listing(raw):
        return _formats_for(raw, "TSX")

    # Rule 5 — default to US; downstream APIs return error dicts if wrong
    return _formats_for(raw, "UNKNOWN-US")
