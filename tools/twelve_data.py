"""
twelve_data.py — Twelve Data API for multi-asset time series.

Twelve Data free tier: 800 API credits/day, 8 requests/minute.
Each time_series call = 1 credit. Batch endpoint = 1 credit per symbol.

API key registration (free): https://twelvedata.com/register
Secret Manager secret name:  twelve-data-key
Environment variable:        TWELVE_DATA_KEY

Primary use cases:
  1. Daily equity OHLCV (vs Finnhub weekly) — denser sparklines and drawdown charts
  2. Forex spot rates — cross-rate context in equity and macro reports
  3. Commodity prices (gold, oil, natgas, copper) — macro/sector analysis
  4. Major indices (SPY, QQQ, VGK, EEM, TLT) — cross-asset correlation

All functions degrade gracefully if the API key is absent.
"""

import json
import datetime
import urllib.request
import urllib.error
import urllib.parse
from typing import Optional

from tools.http_client import get_api_key

_BASE = "https://api.twelvedata.com"


def _td_get(path: str, params: dict) -> dict:
    """Make a GET request to the Twelve Data API."""
    key = get_api_key("TWELVE_DATA_KEY", "twelve-data-key", required=False)
    if not key:
        return {
            "error": (
                "TWELVE_DATA_KEY not configured. "
                "Register free at twelvedata.com/register, then add the key to "
                "Secret Manager as 'twelve-data-key'."
            )
        }
    params["apikey"] = key
    qs  = urllib.parse.urlencode(params)
    url = f"{_BASE}{path}?{qs}"
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "fin-research-agent/1.0"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return {"error": f"Twelve Data HTTP {e.code}: {path}"}
    except urllib.error.URLError as e:
        return {"error": f"Twelve Data unreachable: {e}"}
    except Exception as e:
        return {"error": f"Twelve Data error: {e}"}


def get_daily_prices_twelve(
    symbol: str,
    days: int = 365,
    exchange: str = "",
) -> dict:
    """
    Fetch daily closing prices for an equity, ETF, index, or cryptocurrency.

    Returns a compact list of {date, close} records — suitable for feeding
    into render_sparkline() and render_drawdown_chart() for higher-resolution
    charts than Finnhub's weekly bars.

    Args:
        symbol:   Ticker symbol (e.g. "AAPL", "SPY", "BTC/USD").
                  For non-US stocks add exchange suffix: "VOD:LON", "SAP:XETRA".
        days:     Approximate calendar days of history (default 365 = 1 year daily).
        exchange: Optional exchange override (e.g. "NASDAQ", "NYSE").

    Returns:
        Dictionary with:
          - symbol, interval="1day"
          - records: list of {date (str), open, high, low, close, volume}
          - closes:  list of close prices (oldest first) — ready for chart tools
          - dates:   list of date strings aligned with closes
          - count:   number of records
    """
    outputsize = min(days, 5000)  # Twelve Data max per call
    params = {
        "symbol":     symbol.upper(),
        "interval":   "1day",
        "outputsize": outputsize,
        "order":      "ASC",  # oldest first (consistent with quant_tools convention)
    }
    if exchange:
        params["exchange"] = exchange

    data = _td_get("/time_series", params)

    if "error" in data or data.get("status") == "error":
        return {
            "symbol":  symbol,
            "error":   data.get("error") or data.get("message", "Unknown Twelve Data error"),
            "source":  "Twelve Data /time_series",
        }

    values = data.get("values", [])
    if not values:
        return {
            "symbol": symbol,
            "error":  "No data returned — symbol may not be supported on this plan",
            "source": "Twelve Data /time_series",
        }

    records = []
    closes  = []
    dates   = []
    for v in values:
        try:
            close = float(v["close"])
        except (KeyError, ValueError, TypeError):
            continue
        rec = {
            "date":   v.get("datetime", ""),
            "open":   float(v["open"])   if v.get("open")   else None,
            "high":   float(v["high"])   if v.get("high")   else None,
            "low":    float(v["low"])    if v.get("low")    else None,
            "close":  close,
            "volume": int(v["volume"])   if v.get("volume") else None,
        }
        records.append(rec)
        closes.append(close)
        dates.append(rec["date"])

    meta = data.get("meta", {})
    return {
        "symbol":       symbol.upper(),
        "name":         meta.get("instrument_name", ""),
        "exchange":     meta.get("exchange", ""),
        "interval":     "1day",
        "fetched_date": datetime.date.today().isoformat(),
        "source":       "Twelve Data /time_series",
        "records":      records,
        "closes":       closes,
        "dates":        dates,
        "count":        len(records),
    }


def get_forex_rates_twelve(
    pairs: list[str],
    interval: str = "1day",
    outputsize: int = 90,
) -> dict:
    """
    Fetch historical exchange rates for one or more forex pairs.

    Useful for cross-asset context in equity research (USD strength impact)
    and macro reports (FX regime analysis, carry trades, EM currency stress).

    Args:
        pairs:      List of forex pairs in Twelve Data format (e.g.
                    ["EUR/USD", "GBP/USD", "USD/JPY", "USD/CNY"]).
        interval:   Data frequency — "1day" (default), "1week", "1month".
        outputsize: Number of periods to return (default 90 = ~3 months daily).

    Returns:
        Dictionary keyed by pair, each with:
          - closes: list of closing rates (oldest first)
          - dates:  aligned date strings
          - latest: most recent rate
    """
    results = {}
    for pair in pairs[:6]:  # cap to avoid burning daily quota
        params = {
            "symbol":     pair,
            "interval":   interval,
            "outputsize": outputsize,
            "order":      "ASC",
        }
        data = _td_get("/time_series", params)

        if "error" in data or data.get("status") == "error":
            results[pair] = {
                "error": data.get("error") or data.get("message", "No data")
            }
            continue

        values = data.get("values", [])
        closes = []
        dates  = []
        for v in values:
            try:
                closes.append(float(v["close"]))
                dates.append(v.get("datetime", ""))
            except (KeyError, ValueError):
                continue

        results[pair] = {
            "closes":  closes,
            "dates":   dates,
            "latest":  closes[-1] if closes else None,
            "count":   len(closes),
        }

    return {
        "pairs":        pairs,
        "interval":     interval,
        "fetched_date": datetime.date.today().isoformat(),
        "source":       "Twelve Data /time_series (forex)",
        "data":         results,
    }


def get_cross_asset_snapshot_twelve(
    symbols: Optional[list[str]] = None,
) -> dict:
    """
    Fetch the current price and 1-day/1-week change for a basket of cross-asset
    instruments in a single batch call.

    Default basket covers key risk-on/risk-off signals useful for macro research:
      Equities: SPY, QQQ, IWM, VGK (Europe), EEM (EM)
      Bonds:    TLT (long-duration), HYG (high yield), EMB (EM bonds)
      Commodities: GLD (gold), SLV (silver), USO (oil), PDBC
      Forex:    UUP (USD index proxy)

    Args:
        symbols: Override the default basket with a custom list (max 10).

    Returns:
        Dictionary with per-symbol snapshot: price, change_1d_pct, change_1w_pct.
    """
    if symbols is None:
        symbols = ["SPY", "QQQ", "IWM", "VGK", "EEM", "TLT", "HYG", "GLD", "USO", "UUP"]

    symbols = symbols[:10]  # Twelve Data batch limit on free tier
    params  = {"symbol": ",".join(symbols)}
    data    = _td_get("/quote", params)

    if "error" in data:
        return {"error": data["error"], "source": "Twelve Data /quote"}

    # Batch response: either a list or a dict keyed by symbol
    if isinstance(data, dict) and len(symbols) == 1:
        data = {symbols[0]: data}

    results = {}
    for sym, q in (data.items() if isinstance(data, dict) else {}.items()):
        if not isinstance(q, dict) or q.get("status") == "error":
            results[sym] = {"error": q.get("message", "No data") if isinstance(q, dict) else "No data"}
            continue
        try:
            price      = float(q.get("close", q.get("price", 0)))
            prev_close = float(q.get("previous_close", price))
            change_1d  = round((price - prev_close) / prev_close * 100, 2) if prev_close else None
        except (TypeError, ValueError, ZeroDivisionError):
            price, change_1d = None, None

        results[sym] = {
            "price":        price,
            "change_1d_pct": change_1d,
            "name":         q.get("name", ""),
            "exchange":     q.get("exchange", ""),
        }

    return {
        "fetched_date": datetime.date.today().isoformat(),
        "source":       "Twelve Data /quote (batch)",
        "snapshot":     results,
        "interpretation": (
            "Risk-on: SPY/QQQ/EEM up, TLT flat/down, GLD flat, USO up. "
            "Risk-off: TLT/GLD up, SPY/EEM down, USO down."
        ),
    }
