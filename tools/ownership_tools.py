"""
ownership_tools.py — Institutional and insider ownership data from SEC EDGAR.

Data sources (all free, no additional API key required):
  - EDGAR company Atom feed: SC 13G / SC 13D filings about the subject company
  - EDGAR filing index pages: actual institution names from SC 13G filers
  - EDGAR XBRL company facts: shares outstanding, public float

How SC 13G/D mapping works in EDGAR:
  The EDGAR company page (using the subject company's CIK) lists all SC 13G/D
  filings filed by investors about that company. Each filing's accession number
  prefix is the filing AGENT's CIK (e.g., Toppan Merrill), NOT the institution's
  CIK. The actual investor name is embedded in the filing index HTML under the
  '<span class="companyName">NAME (Filed by)</span>' pattern.
"""

import re
import time
import datetime
import threading
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from typing import Optional

from tools.sec_filings import _edgar_get, _get_cik, _EDGAR_LOCK, _LAST_REQUEST_TIME
from tools.http_client import handle_api_errors

_EDGAR_USER_AGENT = __import__('os').environ.get(
    "SEC_USER_AGENT", "FinResearchAgent your-email@example.com"
)
_ATOM_NS = "http://www.w3.org/2005/Atom"


def _edgar_html_get(url: str) -> str:
    """
    Rate-limited GET for EDGAR HTML pages (filing index pages).
    Returns the HTML string, or empty string on error.
    """
    global _LAST_REQUEST_TIME
    with _EDGAR_LOCK:
        elapsed = time.time() - _LAST_REQUEST_TIME
        if elapsed < 0.11:
            time.sleep(0.11 - elapsed)
        _LAST_REQUEST_TIME = time.time()

    try:
        req = urllib.request.Request(url, headers={"User-Agent": _EDGAR_USER_AGENT})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except Exception:
        return ""


def _extract_filer_name(index_html: str) -> Optional[str]:
    """
    Extract the institution name from a filing index page.

    The pattern is: <span class="companyName">INSTITUTION NAME (Filed by)</span>
    """
    m = re.search(
        r'class="companyName"[^>]*>\s*(.*?)\s*\(Filed by\)',
        index_html,
        re.IGNORECASE,
    )
    if m:
        # Strip HTML tags from the match
        name = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        return name if name else None
    return None


@handle_api_errors("EDGAR ownership get_major_holders_edgar")
def get_major_holders_edgar(ticker: str) -> dict:
    """
    Fetch the list of shareholders holding ≥5% of a company's stock via SEC EDGAR.

    Uses the EDGAR company page Atom feed to list SC 13G and SC 13D filings filed
    about the company, then fetches each filing index to extract the institution name.

    SC 13G = passive investor (≥5% stake, no intent to influence management)
    SC 13D = active investor (≥5% stake, may seek to influence control)

    Args:
        ticker: Stock ticker symbol (e.g., "HOOD", "AAPL").

    Returns:
        Dictionary with:
          - major_holders: list of dicts with entity_name, form_type, filing_date
          - count: total ≥5% holder entries found
          - coverage_note: guidance on retrieving exact ownership %
    """
    cik = _get_cik(ticker)
    cik_int = int(cik)

    atom_url = (
        f"https://www.sec.gov/cgi-bin/browse-edgar"
        f"?action=getcompany&CIK={cik_int}&type=SC+13"
        f"&dateb=&owner=include&count=40&search_text=&output=atom"
    )

    html_atom = _edgar_html_get(atom_url)
    if not html_atom:
        return {
            "ticker": ticker.upper(),
            "error": "EDGAR Atom feed unavailable",
            "major_holders": [],
            "count": 0,
        }

    try:
        tree = ET.fromstring(html_atom)
    except ET.ParseError:
        return {
            "ticker": ticker.upper(),
            "error": "Could not parse EDGAR Atom feed",
            "major_holders": [],
            "count": 0,
        }

    entries = tree.findall(f"{{{_ATOM_NS}}}entry")
    holders = []

    for entry in entries[:20]:  # cap at 20 entries to avoid token bloat
        # Extract form type from <category term="SC 13G/A">
        form_type = ""
        cat = entry.find(f"{{{_ATOM_NS}}}category")
        if cat is not None:
            form_type = cat.get("term", "")

        # Skip if not SC 13G/D family
        if not any(t in form_type for t in ("SC 13G", "SC 13D")):
            continue

        # Extract filing date and href from content block
        content = entry.find(f"{{{_ATOM_NS}}}content")
        filing_date = ""
        filing_href = ""
        acc_number = ""
        if content is not None:
            date_el = content.find(f"{{{_ATOM_NS}}}filing-date")
            href_el  = content.find(f"{{{_ATOM_NS}}}filing-href")
            acc_el   = content.find(f"{{{_ATOM_NS}}}accession-number")
            if date_el is not None:
                filing_date = (date_el.text or "").strip()
            if href_el is not None:
                filing_href = (href_el.text or "").strip()
            if acc_el is not None:
                acc_number = (acc_el.text or "").strip()

        # Fetch the filing index page to extract the institution name
        institution_name = None
        if filing_href:
            index_html = _edgar_html_get(filing_href)
            institution_name = _extract_filer_name(index_html)

        holders.append({
            "entity_name":  institution_name or "Name not parsed",
            "form_type":    form_type,
            "filing_date":  filing_date,
            "accession_number": acc_number,
            "filing_url":   filing_href,
            "threshold":    "≥5% of shares outstanding",
        })

    # Sort by filing date descending (most recent first)
    holders.sort(key=lambda h: h.get("filing_date", ""), reverse=True)

    return {
        "ticker": ticker.upper(),
        "cik": cik,
        "fetched_date": datetime.date.today().isoformat(),
        "source": "SEC EDGAR SC 13G / SC 13D filings",
        "major_holders": holders,
        "count": len(holders),
        "coverage_note": (
            f"Found {len(holders)} ≥5% holder filing(s). "
            "Exact ownership % is inside each filing document. "
            "Use search_web('[TICKER] institutional ownership 13F holders') "
            "to get parsed percentage data from financial data aggregators."
        ),
    }


@handle_api_errors("EDGAR ownership get_ownership_summary_edgar")
def get_ownership_summary_edgar(ticker: str) -> dict:
    """
    Fetch shares outstanding, public float, and dilution data from EDGAR XBRL.

    Combines:
      1. CommonStockSharesOutstanding — total diluted shares (us-gaap)
      2. EntityPublicFloat            — USD market value of non-affiliate float (dei)

    These together allow computing:
      - Float % vs total shares (from price + public float ÷ (shares × price))
      - Dilution trend from share count history

    Args:
        ticker: Stock ticker symbol.

    Returns:
        Structured dictionary with share data and analyst instructions for
        combining with major holders to form the full ownership picture.
    """
    from tools.sec_filings import get_specific_fact

    shares_outstanding = get_specific_fact(ticker, "CommonStockSharesOutstanding", "us-gaap")
    public_float       = get_specific_fact(ticker, "EntityPublicFloat", "dei")

    def latest_annual(fact_dict, n: int = 4):
        return [
            v for v in fact_dict.get("values", [])
            if v.get("form") in ("10-K", "10-Q")
        ][:n]

    shares_vals = latest_annual(shares_outstanding)
    float_vals  = latest_annual(public_float)

    # Compute share count change (dilution)
    dilution_note = None
    if len(shares_vals) >= 2:
        latest_shares  = shares_vals[0].get("value", 0) or 0
        earlier_shares = shares_vals[-1].get("value", 0) or 0
        if earlier_shares > 0:
            pct_change = round((latest_shares - earlier_shares) / earlier_shares * 100, 2)
            dilution_note = (
                f"Share count changed {'+' if pct_change >= 0 else ''}{pct_change}% "
                f"from {shares_vals[-1].get('end_date', 'N/A')} to "
                f"{shares_vals[0].get('end_date', 'N/A')}"
            )

    return {
        "ticker": ticker.upper(),
        "fetched_date": datetime.date.today().isoformat(),
        "source": "SEC EDGAR XBRL (us-gaap + dei)",
        "shares_outstanding_history": shares_vals,
        "public_float_history": float_vals,
        "dilution_note": dilution_note,
        "agent_instructions": (
            "Combine with get_major_holders_edgar() for ≥5% institutional holders. "
            "Use search_web('[TICKER] proxy statement insider ownership') to find "
            "management/director ownership % from the DEF 14A proxy statement. "
            "Cross-reference share count trend with SBC and buyback data for net dilution."
        ),
    }
