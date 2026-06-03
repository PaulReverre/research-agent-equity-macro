"""
fmp_data.py — Financial data tools using the Financial Modeling Prep (FMP) REST API.

Provides deep fundamental data: income statements, balance sheets, cash flows,
valuation metrics, and analyst estimates. Works on Cloud Run (REST-based, no IP blocking).

Free tier: 250 API calls/day — ~25 tickers/day at 10 calls/ticker.
API key registration: https://financialmodelingprep.com  (free, no credit card)
Secret Manager secret name: fmp-api-key
Environment variable: FMP_API_KEY

All functions are synchronous (called via loop.run_in_executor from async code).
All functions return an error dict on failure — the pipeline continues even if
individual sources fail.
"""

import datetime

from tools.http_client import get_api_key, api_get_with_auth, handle_api_errors

_FMP_BASE   = "https://financialmodelingprep.com/api/v3"
_FMP_BASE_V4 = "https://financialmodelingprep.com/api/v4"


def _fmp_get(path: str, params: dict = None):
    """Make a GET request to the FMP v3 API. Returns parsed JSON (list or dict)."""
    key = get_api_key("FMP_API_KEY", "fmp-api-key")
    return api_get_with_auth(
        _FMP_BASE, path,
        auth_param=("apikey", key),
        params=params,
        timeout=15,
        source_label="FMP",
    )


def _fmp_get_v4(path: str, params: dict = None):
    """Make a GET request to the FMP v4 API. Returns parsed JSON (list or dict)."""
    key = get_api_key("FMP_API_KEY", "fmp-api-key")
    return api_get_with_auth(
        _FMP_BASE_V4, path,
        auth_param=("apikey", key),
        params=params,
        timeout=15,
        source_label="FMP v4",
    )


# ── Income Statement ───────────────────────────────────────────────────────────

@handle_api_errors("FMP get_income_statement_fmp")
def get_income_statement_fmp(ticker: str) -> dict:
    """
    Fetch annual and quarterly income statements from FMP.

    Returns up to 4 annual periods and 8 quarterly periods.
    Includes: Revenue, Gross Profit, EBITDA, Operating Income, Net Income,
    EPS (basic + diluted), R&D, SG&A, interest expense, tax rate.

    Args:
        ticker: Stock ticker symbol (e.g., "AAPL")

    Returns:
        Dictionary with annual and quarterly income statement data.
    """
    annual    = _fmp_get(f"/income-statement/{ticker}", {"limit": 4})
    quarterly = _fmp_get(f"/income-statement/{ticker}", {"period": "quarter", "limit": 8})

    return {
        "ticker": ticker,
        "fetched_date": datetime.date.today().isoformat(),
        "source": "FMP /income-statement",
        "annual": annual if isinstance(annual, list) else [],
        "quarterly": quarterly if isinstance(quarterly, list) else [],
    }


# ── Balance Sheet ──────────────────────────────────────────────────────────────

@handle_api_errors("FMP get_balance_sheet_fmp")
def get_balance_sheet_fmp(ticker: str) -> dict:
    """
    Fetch annual and quarterly balance sheets from FMP.

    Returns up to 4 annual periods and 8 quarterly periods.
    Includes: Total assets, Total liabilities, Shareholders equity,
    Cash & equivalents, Total debt, Net debt, Goodwill, Working capital.

    Args:
        ticker: Stock ticker symbol

    Returns:
        Dictionary with annual and quarterly balance sheet data.
    """
    annual    = _fmp_get(f"/balance-sheet-statement/{ticker}", {"limit": 4})
    quarterly = _fmp_get(f"/balance-sheet-statement/{ticker}", {"period": "quarter", "limit": 8})

    return {
        "ticker": ticker,
        "fetched_date": datetime.date.today().isoformat(),
        "source": "FMP /balance-sheet-statement",
        "annual": annual if isinstance(annual, list) else [],
        "quarterly": quarterly if isinstance(quarterly, list) else [],
    }


# ── Cash Flow Statement ────────────────────────────────────────────────────────

@handle_api_errors("FMP get_cash_flow_fmp")
def get_cash_flow_fmp(ticker: str) -> dict:
    """
    Fetch annual and quarterly cash flow statements from FMP.

    Returns up to 4 annual periods and 8 quarterly periods.
    Includes: Operating CF, Investing CF, Financing CF, Free Cash Flow,
    CapEx, Dividends paid, Stock buybacks, D&A.

    Args:
        ticker: Stock ticker symbol

    Returns:
        Dictionary with annual and quarterly cash flow data.
    """
    annual    = _fmp_get(f"/cash-flow-statement/{ticker}", {"limit": 4})
    quarterly = _fmp_get(f"/cash-flow-statement/{ticker}", {"period": "quarter", "limit": 8})

    return {
        "ticker": ticker,
        "fetched_date": datetime.date.today().isoformat(),
        "source": "FMP /cash-flow-statement",
        "annual": annual if isinstance(annual, list) else [],
        "quarterly": quarterly if isinstance(quarterly, list) else [],
    }


# ── Key Metrics / Valuation ────────────────────────────────────────────────────

@handle_api_errors("FMP get_key_metrics_fmp")
def get_key_metrics_fmp(ticker: str) -> dict:
    """
    Fetch valuation multiples and key metrics from FMP.

    Returns up to 4 annual periods + 8 quarterly periods.
    Includes: P/E, EV/EBITDA, EV/Revenue, P/FCF, P/B, P/S, PEG,
    Revenue per share, FCF per share, Net Debt/EBITDA, ROIC, ROE.

    Args:
        ticker: Stock ticker symbol

    Returns:
        Dictionary with historical valuation metric data.
    """
    annual    = _fmp_get(f"/key-metrics/{ticker}", {"limit": 4})
    quarterly = _fmp_get(f"/key-metrics/{ticker}", {"period": "quarter", "limit": 8})

    return {
        "ticker": ticker,
        "fetched_date": datetime.date.today().isoformat(),
        "source": "FMP /key-metrics",
        "annual": annual if isinstance(annual, list) else [],
        "quarterly": quarterly if isinstance(quarterly, list) else [],
    }


# ── Analyst Estimates ──────────────────────────────────────────────────────────

@handle_api_errors("FMP get_analyst_estimates_fmp")
def get_analyst_estimates_fmp(ticker: str) -> dict:
    """
    Fetch forward EPS and revenue analyst estimates from FMP.

    Returns consensus analyst estimates for the next 4 annual periods,
    including high/low/average EPS estimates, revenue estimates, and EBITDA estimates.

    Args:
        ticker: Stock ticker symbol

    Returns:
        Dictionary with forward analyst estimate data.
    """
    estimates = _fmp_get(f"/analyst-estimates/{ticker}", {"limit": 4})

    return {
        "ticker": ticker,
        "fetched_date": datetime.date.today().isoformat(),
        "source": "FMP /analyst-estimates",
        "estimates": estimates if isinstance(estimates, list) else [],
        "note": (
            "Forward EPS and revenue consensus estimates. "
            "For current analyst Buy/Sell/Hold ratings, see analyst_ratings_finnhub "
            "or search the web for current consensus."
        ),
    }


# ── Earnings Call Transcript ───────────────────────────────────────────────────

@handle_api_errors("FMP get_earnings_transcript_fmp")
def get_earnings_transcript_fmp(ticker: str) -> dict:
    """
    Fetch the verbatim text of the most recent earnings call transcript from FMP.

    Two-step process:
      1. List available transcripts (FMP v4) to find the most recent quarter/year.
      2. Fetch the full transcript content for that quarter (FMP v3).

    The transcript is capped at 16,000 characters to stay token-efficient.
    If truncation is needed, the first 8,000 chars (prepared remarks) and last
    8,000 chars (Q&A session close) are preserved.

    Args:
        ticker: Stock ticker symbol (e.g., "HOOD", "AAPL").

    Returns:
        Dictionary with:
          - quarter (int), year (int), date (str)
          - content: verbatim transcript text (capped at 16,000 chars)
          - char_count: total length before truncation
          - truncated (bool)
          - source: "FMP /earning_call_transcript"
        or {"error": "..."} if unavailable or FMP plan doesn't include transcripts.

    Note:
        FMP earnings call transcripts require a paid FMP plan (Basic tier or above).
        If this returns an error, fall back to search_earnings_transcript() which
        uses Google Search grounding as a secondary source.
    """
    # Step 1 — list available transcripts for this ticker
    transcript_list = _fmp_get_v4("/earning_call_transcript", {"symbol": ticker.upper()})

    if not isinstance(transcript_list, list) or not transcript_list:
        return {
            "ticker": ticker,
            "error": (
                "FMP transcript list unavailable — plan may not include transcripts, "
                "or ticker not covered. Fall back to search_earnings_transcript()."
            ),
            "source": "FMP /earning_call_transcript",
        }

    # Most recent entry is first in the list
    most_recent = transcript_list[0]
    quarter = most_recent.get("quarter")
    year    = most_recent.get("year")

    if quarter is None or year is None:
        return {
            "ticker": ticker,
            "error": f"FMP transcript list returned entry with no quarter/year: {most_recent}",
            "source": "FMP /earning_call_transcript",
        }

    # Step 2 — fetch the transcript content
    content_data = _fmp_get(
        f"/earning_call_transcript/{ticker.upper()}",
        {"quarter": quarter, "year": year},
    )

    if not isinstance(content_data, list) or not content_data:
        return {
            "ticker": ticker,
            "quarter": quarter,
            "year": year,
            "error": "FMP returned empty transcript content for this quarter.",
            "source": "FMP /earning_call_transcript",
        }

    entry   = content_data[0]
    content = entry.get("content", "").strip()

    if not content:
        return {
            "ticker": ticker,
            "quarter": quarter,
            "year": year,
            "error": "FMP transcript content field is empty.",
            "source": "FMP /earning_call_transcript",
        }

    # Cap at 16,000 chars — preserve first half (prepared remarks) + second half (Q&A close)
    MAX_CHARS = 16_000
    total_chars = len(content)
    if total_chars > MAX_CHARS:
        half = MAX_CHARS // 2
        content = (
            content[:half]
            + "\n\n[...transcript middle truncated for token efficiency...]\n\n"
            + content[-half:]
        )
        truncated = True
    else:
        truncated = False

    return {
        "ticker":      ticker.upper(),
        "quarter":     quarter,
        "year":        year,
        "date":        entry.get("date") or most_recent.get("date", ""),
        "content":     content,
        "char_count":  total_chars,
        "truncated":   truncated,
        "source":      "FMP /earning_call_transcript (verbatim)",
        "fetched_date": datetime.date.today().isoformat(),
    }
