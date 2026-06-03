"""
sentiment_data.py — Free-tier sentiment APIs (no API key required).

Sources:
  - Alternative.me Fear & Greed Index   https://api.alternative.me/fng/
  - StockTwits public stream             https://api.stocktwits.com/api/2/streams/symbol/

Both endpoints are public, require no authentication, and return compact JSON.
"""

import json
import urllib.request
import urllib.error
from typing import Optional


def get_fear_greed_index() -> dict:
    """
    Fetch the current CNN Fear & Greed Index from alternative.me.

    The index aggregates 7 market indicators (volatility, momentum, safe-haven
    demand, put/call ratio, junk bond spread, breadth, and market strength)
    into a single 0–100 score.

    Returns:
        Dictionary with:
          - value (int): 0–100 score
          - classification (str): "Extreme Fear" / "Fear" / "Neutral" / "Greed" / "Extreme Greed"
          - timestamp (str): last update timestamp
          - previous_close (dict): yesterday's reading for comparison
        or {"error": "..."} on failure.
    """
    url = "https://api.alternative.me/fng/?limit=2&format=json"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "fin-research-agent/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read())

        readings = data.get("data", [])
        if not readings:
            return {"error": "No data returned from Fear & Greed API"}

        current = readings[0]
        result = {
            "value": int(current["value"]),
            "classification": current["value_classification"],
            "timestamp": current.get("timestamp", ""),
        }

        if len(readings) > 1:
            prev = readings[1]
            result["previous_close"] = {
                "value": int(prev["value"]),
                "classification": prev["value_classification"],
            }
            delta = int(current["value"]) - int(prev["value"])
            result["1d_change"] = delta
            result["direction"] = "improving" if delta > 0 else "deteriorating" if delta < 0 else "unchanged"

        return result

    except urllib.error.URLError as e:
        return {"error": f"Fear & Greed API unreachable: {e}"}
    except Exception as e:
        return {"error": f"Fear & Greed API error: {e}"}


def get_stocktwits_sentiment(symbol: str) -> dict:
    """
    Fetch recent social sentiment for a ticker from StockTwits' public stream.

    Counts bullish vs bearish messages in the most recent ~30 posts to derive
    a sentiment ratio.  This is a soft signal — high post volume with strong
    directional skew is more meaningful than low-volume readings.

    Args:
        symbol: Ticker symbol (e.g., "HOOD", "AAPL").  StockTwits uses the same
                symbols as US exchanges; for crypto append ".X" (e.g., "BTC.X").

    Returns:
        Dictionary with:
          - symbol (str)
          - total_messages (int): messages in current stream page
          - bullish_count (int)
          - bearish_count (int)
          - bullish_pct (float): % of sentiment-tagged messages that are bullish
          - dominant_sentiment (str): "Bullish" / "Bearish" / "Neutral"
          - watchers (int): number of users watching this symbol
        or {"error": "..."} on failure.
    """
    url = f"https://api.stocktwits.com/api/2/streams/symbol/{symbol.upper()}.json"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "fin-research-agent/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read())

        messages = data.get("messages", [])
        if not messages:
            return {"symbol": symbol, "error": "No messages returned — symbol may not be tracked"}

        bullish = sum(
            1 for m in messages
            if m.get("entities", {}).get("sentiment", {}) and
               m["entities"]["sentiment"].get("basic") == "Bullish"
        )
        bearish = sum(
            1 for m in messages
            if m.get("entities", {}).get("sentiment", {}) and
               m["entities"]["sentiment"].get("basic") == "Bearish"
        )
        tagged = bullish + bearish
        bullish_pct = round(bullish / tagged * 100, 1) if tagged > 0 else None

        symbol_info = data.get("symbol", {})
        watchers = symbol_info.get("watchlist_count", None)

        dominant = (
            "Bullish" if bullish_pct is not None and bullish_pct > 60
            else "Bearish" if bullish_pct is not None and bullish_pct < 40
            else "Neutral"
        )

        return {
            "symbol": symbol.upper(),
            "total_messages": len(messages),
            "bullish_count": bullish,
            "bearish_count": bearish,
            "sentiment_tagged_count": tagged,
            "bullish_pct": bullish_pct,
            "dominant_sentiment": dominant,
            "watchers": watchers,
            "note": (
                "Low volume — treat as anecdotal" if len(messages) < 10
                else "Based on most recent stream page (~30 messages)"
            ),
        }

    except urllib.error.HTTPError as e:
        if e.code == 429:
            return {"symbol": symbol, "error": "StockTwits rate limit hit — retry later"}
        if e.code == 404:
            return {"symbol": symbol, "error": f"Symbol '{symbol}' not found on StockTwits"}
        return {"symbol": symbol, "error": f"StockTwits HTTP {e.code}"}
    except urllib.error.URLError as e:
        return {"symbol": symbol, "error": f"StockTwits unreachable: {e}"}
    except Exception as e:
        return {"symbol": symbol, "error": f"StockTwits error: {e}"}
