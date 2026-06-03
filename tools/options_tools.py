"""
options_tools.py — Options market intelligence data.

Sources:
  1. CBOE delayed options chain  https://cdn.cboe.com/api/global/delayed_quotes/options/
     Free, no key, 15-min delayed. Used by cboe.com public delayed quote pages.
     Contract symbols encode expiry/type/strike: {TICKER}{YYMMDD}{C|P}{STRIKE*1000}

All functions return structured dicts on success, {"error": "..."} on failure.
"""

import re
import json
import datetime
import urllib.request
import urllib.error
from typing import Optional


def _parse_option_symbol(symbol: str) -> Optional[dict]:
    """
    Parse a CBOE option symbol into its components.

    Format: {TICKER}{YYMMDD}{C|P}{STRIKE_PADDED}
    Example: HOOD260515C00007500 → ticker=HOOD, expiry=2026-05-15, type=C, strike=75.0

    Returns dict with keys: ticker, expiry, option_type, strike — or None on failure.
    """
    m = re.match(r"^([A-Z.]+)(\d{6})([CP])(\d+)$", symbol)
    if not m:
        return None
    ticker, date_str, opt_type, strike_str = m.groups()
    try:
        expiry = datetime.datetime.strptime(date_str, "%y%m%d").date().isoformat()
        strike = int(strike_str) / 1000.0
        return {"ticker": ticker, "expiry": expiry, "option_type": opt_type, "strike": strike}
    except ValueError:
        return None


def get_options_chain_cboe(ticker: str) -> dict:
    """
    Fetch the delayed (15-min) options chain for a US equity from CBOE.

    Provides the quant analyst with:
      - iv30: 30-day implied volatility (pre-computed by CBOE, most reliable metric)
      - Put/call volume and open interest ratios (sentiment signal)
      - Max pain price (strike at which total OI losses to buyers is minimised)
      - Top OI strikes (support/resistance proxy from options positioning)
      - Near-term vs next-term breakdown by expiry

    Args:
        ticker: US equity ticker symbol (e.g., "HOOD", "AAPL").

    Returns:
        Dictionary with:
          - iv30_pct: CBOE 30-day implied volatility (annualised %)
          - iv30_change_pct: day-over-day change in IV30
          - near_term_expiry / next_term_expiry
          - near_term / next_term: per-expiry put/call stats
          - max_pain_strike: price at which option buyers lose the most at expiry
          - top_oi_strikes: top 10 strikes by combined open interest
          - interpretation: plain-English signal summary
        or {"error": "..."} on failure.
    """
    url = f"https://cdn.cboe.com/api/global/delayed_quotes/options/{ticker.upper()}.json"

    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; FinResearchAgent)",
                "Accept": "application/json",
                "Referer": "https://www.cboe.com/",
            },
        )
        with urllib.request.urlopen(req, timeout=14) as resp:
            raw = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 403:
            return {
                "ticker": ticker,
                "error": (
                    "CBOE options chain returned 403. "
                    "Use search_web('{ticker} options IV put/call ratio max pain') for a manual lookup."
                ),
            }
        if e.code == 404:
            return {"ticker": ticker, "error": f"'{ticker}' not found on CBOE options chain"}
        return {"ticker": ticker, "error": f"CBOE HTTP {e.code}"}
    except urllib.error.URLError as e:
        return {"ticker": ticker, "error": f"CBOE unreachable: {e}"}
    except Exception as e:
        return {"ticker": ticker, "error": f"CBOE parse error: {e}"}

    data = raw.get("data", {})
    if not data:
        return {"ticker": ticker, "error": "CBOE returned empty data block"}

    current_price = data.get("current_price")
    iv30          = data.get("iv30")          # CBOE 30-day IV (decimal, e.g. 0.72 = 72%)
    iv30_change   = data.get("iv30_change")
    raw_contracts = data.get("options", [])

    # ── Parse each contract ────────────────────────────────────────────────────
    contracts = []
    for c in raw_contracts:
        parsed = _parse_option_symbol(c.get("option", ""))
        if not parsed:
            continue
        contracts.append({
            "expiry":      parsed["expiry"],
            "option_type": parsed["option_type"],
            "strike":      parsed["strike"],
            "volume":      c.get("volume") or 0.0,
            "open_interest": c.get("open_interest") or 0.0,
            "iv":          c.get("iv"),          # per-contract IV (0 for deep ITM)
            "delta":       c.get("delta"),
        })

    # ── Group by expiry ────────────────────────────────────────────────────────
    expiries = sorted(set(c["expiry"] for c in contracts))
    if not expiries:
        return {"ticker": ticker, "current_price": current_price, "iv30_pct": round(iv30 * 100, 1) if iv30 else None, "error": "No parseable option contracts"}

    def summarise_expiry(exp: str) -> dict:
        exp_contracts = [c for c in contracts if c["expiry"] == exp]
        calls = [c for c in exp_contracts if c["option_type"] == "C"]
        puts  = [c for c in exp_contracts if c["option_type"] == "P"]

        call_vol = sum(c["volume"] for c in calls)
        put_vol  = sum(c["volume"] for c in puts)
        call_oi  = sum(c["open_interest"] for c in calls)
        put_oi   = sum(c["open_interest"] for c in puts)

        pc_vol = round(put_vol / call_vol, 2) if call_vol > 0 else None
        pc_oi  = round(put_oi  / call_oi,  2) if call_oi  > 0 else None

        # Max pain: minimise total ITM value to option buyers across all strikes
        max_pain = _compute_max_pain(
            [(c["strike"], c["open_interest"]) for c in calls],
            [(c["strike"], c["open_interest"]) for c in puts],
            current_price,
        )

        # Top OI strikes
        oi_map: dict[float, float] = {}
        for c in exp_contracts:
            oi_map[c["strike"]] = oi_map.get(c["strike"], 0.0) + c["open_interest"]
        top_oi = sorted(oi_map.items(), key=lambda x: -x[1])[:10]

        return {
            "contract_count":        len(exp_contracts),
            "call_volume":           int(call_vol),
            "put_volume":            int(put_vol),
            "put_call_volume_ratio": pc_vol,
            "call_oi":               int(call_oi),
            "put_oi":                int(put_oi),
            "put_call_oi_ratio":     pc_oi,
            "max_pain_strike":       max_pain,
            "top_oi_strikes":        [{"strike": s, "total_oi": int(oi)} for s, oi in top_oi],
        }

    near_exp = expiries[0]
    next_exp = expiries[1] if len(expiries) > 1 else None
    near_summary = summarise_expiry(near_exp)
    next_summary = summarise_expiry(next_exp) if next_exp else None

    # ── Global max pain (using near-term expiry) ───────────────────────────────
    global_max_pain = near_summary.get("max_pain_strike")

    # ── Build interpretation ───────────────────────────────────────────────────
    interp_parts = []
    if iv30:
        interp_parts.append(f"IV30 = {round(iv30, 1)}% (30-day implied vol, CBOE computed)")
    pc = near_summary.get("put_call_volume_ratio")
    if pc is not None:
        label = (
            f"elevated bearish hedging ({pc}×)"  if pc > 1.3
            else f"call-skewed flow ({pc}×)"      if pc < 0.7
            else f"neutral positioning ({pc}×)"
        )
        interp_parts.append(f"Near-term P/C vol ratio: {label}")
    if global_max_pain and current_price:
        diff_pct = round((global_max_pain - current_price) / current_price * 100, 1)
        interp_parts.append(
            f"Max pain: ${global_max_pain} ({'+' if diff_pct >= 0 else ''}{diff_pct}% from spot)"
        )

    return {
        "ticker":             ticker.upper(),
        "current_price":      current_price,
        "fetched_date":       datetime.date.today().isoformat(),
        "source":             "CBOE delayed quotes (15-min delay)",
        "iv30_pct":           round(iv30, 1) if iv30 else None,          # already in % (e.g. 60.1 = 60.1%)
        "iv30_change_pct":    round(iv30_change, 2) if iv30_change else None,
        "expiry_dates_available": expiries[:8],
        "near_term_expiry":   near_exp,
        "near_term":          near_summary,
        "next_term_expiry":   next_exp,
        "next_term":          next_summary,
        "interpretation":     "; ".join(interp_parts) if interp_parts else "Insufficient data",
    }


def _compute_max_pain(
    calls: list[tuple[float, float]],   # (strike, open_interest)
    puts:  list[tuple[float, float]],
    current_price: Optional[float],
) -> Optional[float]:
    """Max pain: strike at which sum of in-the-money OI dollar loss to option buyers is minimised."""
    all_strikes = set(s for s, _ in calls + puts)
    if not all_strikes:
        return None

    min_pain = float("inf")
    max_pain_strike = None

    for test_s in sorted(all_strikes):
        pain = 0.0
        for strike, oi in calls:
            if test_s > strike:   # call is ITM at test_s
                pain += (test_s - strike) * oi
        for strike, oi in puts:
            if test_s < strike:   # put is ITM at test_s
                pain += (strike - test_s) * oi
        if pain < min_pain:
            min_pain = pain
            max_pain_strike = test_s

    return max_pain_strike
