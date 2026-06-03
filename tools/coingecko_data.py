"""
coingecko_data.py — CoinGecko public API (free, no key required).

Rate limit: ~30 req/min on the public tier.  All calls use a conservative
8-second timeout and return structured error dicts on failure.

Used by:
  - data_harvester (equity path): for companies with material crypto exposure
    (e.g., Coinbase, Robinhood, MicroStrategy, Block, PayPal)
  - quant_modeler_equity: for crypto correlation in Block 3 (Factor Exposure)
  - macro_data_agent: for crypto market-cap / BTC dominance as a risk-on signal
"""

import json
import urllib.request
import urllib.error
from typing import Optional, Union

_BASE = "https://api.coingecko.com/api/v3"


def _get(path: str, params: dict = None) -> Union[dict, list]:
    """Internal helper — constructs URL, fetches JSON, returns parsed result."""
    if params:
        qs = "&".join(f"{k}={v}" for k, v in params.items())
        url = f"{_BASE}{path}?{qs}"
    else:
        url = f"{_BASE}{path}"

    try:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "fin-research-agent/1.0",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise RuntimeError("CoinGecko rate limit — too many requests")
        raise RuntimeError(f"CoinGecko HTTP {e.code}: {path}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"CoinGecko unreachable: {e}")


def get_crypto_market_snapshot(coin_ids: list[str]) -> dict:
    """
    Fetch current price, market cap, 24h volume, and 24h/7d/30d price change
    for one or more cryptocurrencies.

    Use this for companies with direct crypto revenue exposure to provide
    context on the underlying asset performance (e.g., HOOD's crypto trading
    revenue vs BTC/ETH price, COIN's correlation with crypto market cap).

    Args:
        coin_ids: CoinGecko coin IDs (e.g., ["bitcoin", "ethereum", "solana"]).
                  Use the ID from coingecko.com — NOT the ticker symbol.

    Returns:
        Dictionary keyed by coin_id, each containing:
          - usd_price, market_cap_usd, volume_24h_usd
          - price_change_24h_pct, price_change_7d_pct, price_change_30d_pct
          - ath_usd, ath_change_pct (% from all-time high)
          - market_cap_rank
        or {"error": "..."} on failure.
    """
    try:
        ids_str = ",".join(coin_ids[:10])  # cap at 10 to avoid large responses
        data = _get(
            "/coins/markets",
            {
                "vs_currency": "usd",
                "ids": ids_str,
                "order": "market_cap_desc",
                "per_page": "10",
                "page": "1",
                "price_change_percentage": "24h,7d,30d",
            },
        )
        if not isinstance(data, list):
            return {"error": "Unexpected response format from CoinGecko"}

        result = {}
        for coin in data:
            cid = coin.get("id", "unknown")
            result[cid] = {
                "name": coin.get("name"),
                "symbol": coin.get("symbol", "").upper(),
                "usd_price": coin.get("current_price"),
                "market_cap_usd": coin.get("market_cap"),
                "volume_24h_usd": coin.get("total_volume"),
                "price_change_24h_pct": coin.get("price_change_percentage_24h_in_currency"),
                "price_change_7d_pct": coin.get("price_change_percentage_7d_in_currency"),
                "price_change_30d_pct": coin.get("price_change_percentage_30d_in_currency"),
                "ath_usd": coin.get("ath"),
                "ath_change_pct": coin.get("ath_change_percentage"),
                "market_cap_rank": coin.get("market_cap_rank"),
                "last_updated": coin.get("last_updated"),
            }

        if not result:
            return {"error": f"No data returned — check coin IDs: {coin_ids}"}

        return result

    except RuntimeError as e:
        return {"error": str(e)}
    except Exception as e:
        return {"error": f"CoinGecko snapshot error: {e}"}


def get_global_crypto_metrics() -> dict:
    """
    Fetch global cryptocurrency market statistics.

    Useful as a macro signal for crypto-correlated equities and as a
    risk-on/risk-off indicator in macro research.

    Returns:
        Dictionary with:
          - total_market_cap_usd
          - total_volume_24h_usd
          - btc_dominance_pct: Bitcoin's share of total crypto market cap
          - eth_dominance_pct
          - market_cap_change_24h_pct
          - active_cryptocurrencies (count)
        or {"error": "..."} on failure.
    """
    try:
        data = _get("/global")
        gd = data.get("data", {})

        market_caps = gd.get("market_cap_percentage", {})
        return {
            "total_market_cap_usd": gd.get("total_market_cap", {}).get("usd"),
            "total_volume_24h_usd": gd.get("total_volume", {}).get("usd"),
            "btc_dominance_pct": round(market_caps.get("btc", 0), 2),
            "eth_dominance_pct": round(market_caps.get("eth", 0), 2),
            "market_cap_change_24h_pct": gd.get("market_cap_change_percentage_24h_usd"),
            "active_cryptocurrencies": gd.get("active_cryptocurrencies"),
            "last_updated": gd.get("updated_at"),
            "interpretation": (
                "Risk-on environment — crypto market cap expanding"
                if (gd.get("market_cap_change_percentage_24h_usd") or 0) > 2
                else "Risk-off — crypto market cap contracting"
                if (gd.get("market_cap_change_percentage_24h_usd") or 0) < -2
                else "Neutral crypto market conditions"
            ),
        }

    except RuntimeError as e:
        return {"error": str(e)}
    except Exception as e:
        return {"error": f"CoinGecko global metrics error: {e}"}
