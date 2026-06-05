"""
quant_tools.py — Technical indicators, statistical models, and chart renderers.

Shared by both Quant Modeler agents (equity and macro).
Uses: standard library only — no external dependencies.

No API keys required — all calculations are performed on data
already fetched by stock_data.py or macro_data.py.
"""

import math
import datetime
import statistics
from typing import Optional


# ── Technical Indicators ───────────────────────────────────────────────────────

def compute_rsi(prices: list[float], period: int = 14) -> Optional[float]:
    """
    Compute the Relative Strength Index (RSI).

    Formula: RSI = 100 - (100 / (1 + RS))
    where RS = average gain / average loss over the period.

    Args:
        prices: List of closing prices (chronological order, oldest first)
        period: Lookback period (default: 14)

    Returns:
        RSI value (0–100) or None if insufficient data.
    """
    if len(prices) < period + 1:
        return None

    gains = []
    losses = []
    for i in range(1, len(prices)):
        change = prices[i] - prices[i - 1]
        if change > 0:
            gains.append(change)
            losses.append(0.0)
        else:
            gains.append(0.0)
            losses.append(abs(change))

    # Use only the last `period` changes
    recent_gains = gains[-period:]
    recent_losses = losses[-period:]

    avg_gain = sum(recent_gains) / period
    avg_loss = sum(recent_losses) / period

    if avg_loss == 0:
        return 100.0

    rs = avg_gain / avg_loss
    rsi = 100 - (100 / (1 + rs))
    return round(rsi, 2)


def compute_sma(prices: list[float], period: int) -> Optional[float]:
    """
    Compute Simple Moving Average (SMA).

    Args:
        prices: List of closing prices (chronological order)
        period: Lookback period (e.g., 20, 50, 200)

    Returns:
        SMA value or None if insufficient data.
    """
    if len(prices) < period:
        return None
    return round(sum(prices[-period:]) / period, 4)


def compute_ema(prices: list[float], period: int) -> Optional[float]:
    """
    Compute Exponential Moving Average (EMA).

    Args:
        prices: List of closing prices (chronological order)
        period: Lookback period

    Returns:
        EMA value or None if insufficient data.
    """
    if len(prices) < period:
        return None

    multiplier = 2 / (period + 1)
    ema = sum(prices[:period]) / period  # Seed with SMA

    for price in prices[period:]:
        ema = (price - ema) * multiplier + ema

    return round(ema, 4)


def compute_macd(prices: list[float], fast: int = 12, slow: int = 26, signal: int = 9) -> dict:
    """
    Compute MACD (Moving Average Convergence Divergence).

    MACD line = 12-day EMA - 26-day EMA
    Signal line = 9-day EMA of MACD line
    Histogram = MACD line - Signal line

    Args:
        prices: List of closing prices (chronological order)
        fast: Fast EMA period (default: 12)
        slow: Slow EMA period (default: 26)
        signal: Signal line EMA period (default: 9)

    Returns:
        Dictionary with MACD line, signal line, histogram, and interpretation.
    """
    if len(prices) < slow + signal:
        return {"error": "Insufficient data", "required_minimum": slow + signal}

    # Phase 3C: O(n) incremental EMA — replaces the O(n²) approach that called
    # compute_ema(prices[:i+1], ...) in a loop (each call re-iterated the full array).
    k_fast = 2 / (fast + 1)
    k_slow = 2 / (slow + 1)

    # Seed both EMAs with the SMA of the first `slow` prices
    ema_fast = sum(prices[:slow]) / slow
    ema_slow = sum(prices[:slow]) / slow

    # Wind fast EMA forward — it has `slow - fast` extra periods to apply
    for price in prices[fast:slow]:
        ema_fast = (price - ema_fast) * k_fast + ema_fast

    # Collect MACD values from index `slow` onward (both EMAs now in sync)
    macd_values = []
    for price in prices[slow:]:
        ema_fast = (price - ema_fast) * k_fast + ema_fast
        ema_slow = (price - ema_slow) * k_slow + ema_slow
        macd_values.append(ema_fast - ema_slow)

    if len(macd_values) < signal:
        return {"error": "Insufficient MACD values for signal line"}

    current_macd = macd_values[-1]

    # Signal line = EMA of MACD values
    multiplier = 2 / (signal + 1)
    signal_line = sum(macd_values[:signal]) / signal
    for m in macd_values[signal:]:
        signal_line = (m - signal_line) * multiplier + signal_line

    histogram = current_macd - signal_line

    return {
        "macd_line": round(current_macd, 4),
        "signal_line": round(signal_line, 4),
        "histogram": round(histogram, 4),
        "crossover": "Bullish" if current_macd > signal_line else "Bearish",
        "momentum": "Strengthening" if histogram > 0 else "Weakening",
    }


def compute_bollinger_bands(prices: list[float], period: int = 20, num_std: float = 2.0) -> dict:
    """
    Compute Bollinger Bands.

    Middle Band = 20-day SMA
    Upper Band = Middle Band + (2 × std dev)
    Lower Band = Middle Band - (2 × std dev)

    Args:
        prices: List of closing prices (chronological order)
        period: SMA period (default: 20)
        num_std: Number of standard deviations (default: 2.0)

    Returns:
        Dictionary with upper, middle, lower bands and current price position.
    """
    if len(prices) < period:
        return {"error": "Insufficient data"}

    recent = prices[-period:]
    middle = sum(recent) / period
    variance = sum((p - middle) ** 2 for p in recent) / period
    std = math.sqrt(variance)

    upper = middle + (num_std * std)
    lower = middle - (num_std * std)
    current = prices[-1]

    bandwidth = (upper - lower) / middle * 100  # % of middle band
    pct_b = (current - lower) / (upper - lower) if (upper - lower) != 0 else 0.5

    return {
        "upper_band": round(upper, 4),
        "middle_band": round(middle, 4),
        "lower_band": round(lower, 4),
        "current_price": round(current, 4),
        "bandwidth_pct": round(bandwidth, 2),
        "percent_b": round(pct_b, 4),  # 0 = at lower, 1 = at upper, >1 = above upper
        "position": (
            "Above upper band (overbought)" if current > upper
            else "Below lower band (oversold)" if current < lower
            else "Within bands"
        ),
    }


def compute_atr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> Optional[float]:
    """
    Compute Average True Range (ATR) — a volatility measure.

    True Range = max(High-Low, |High-PrevClose|, |Low-PrevClose|)
    ATR = 14-day average of True Range

    Args:
        highs: List of high prices
        lows: List of low prices
        closes: List of closing prices
        period: Lookback period (default: 14)

    Returns:
        ATR value or None if insufficient data.
    """
    if len(highs) < period + 1:
        return None

    true_ranges = []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        true_ranges.append(tr)

    return round(sum(true_ranges[-period:]) / period, 4)


# ── Volatility & Risk ──────────────────────────────────────────────────────────

def compute_historical_volatility(prices: list[float], annualize: bool = True) -> Optional[float]:
    """
    Compute historical (realized) volatility from daily returns.

    Args:
        prices: List of closing prices (chronological order)
        annualize: If True, annualize using sqrt(252) — assumes daily data.

    Returns:
        Volatility as a decimal (e.g., 0.25 = 25% annualized) or None.
    """
    if len(prices) < 2:
        return None

    log_returns = [
        math.log(prices[i] / prices[i - 1])
        for i in range(1, len(prices))
        if prices[i - 1] > 0
    ]

    if len(log_returns) < 2:
        return None

    mean = sum(log_returns) / len(log_returns)
    variance = sum((r - mean) ** 2 for r in log_returns) / (len(log_returns) - 1)
    daily_vol = math.sqrt(variance)

    if annualize:
        return round(daily_vol * math.sqrt(252), 4)
    return round(daily_vol, 6)


def compute_max_drawdown(prices: list[float]) -> dict:
    """
    Compute maximum drawdown: the largest peak-to-trough decline.

    Args:
        prices: List of closing prices (chronological order)

    Returns:
        Dictionary with max drawdown %, peak date index, and trough date index.
    """
    if len(prices) < 2:
        return {"max_drawdown_pct": None}

    peak = prices[0]
    peak_idx = 0
    max_drawdown = 0.0
    trough_idx = 0

    for i, price in enumerate(prices):
        if price > peak:
            peak = price
            peak_idx = i
        drawdown = (price - peak) / peak
        if drawdown < max_drawdown:
            max_drawdown = drawdown
            trough_idx = i

    return {
        "max_drawdown_pct": round(max_drawdown * 100, 2),
        "peak_index": peak_idx,
        "trough_index": trough_idx,
        "note": "Negative value indicates drawdown (e.g., -30.5 means 30.5% decline from peak)",
    }


def compute_var(returns: list[float], confidence: float = 0.95) -> Optional[float]:
    """
    Compute Value at Risk (VaR) using the historical simulation method.

    Args:
        returns: List of daily returns as decimals (e.g., [-0.02, 0.01, ...])
        confidence: Confidence level (e.g., 0.95 for 95% VaR)

    Returns:
        VaR as a decimal (e.g., -0.025 = 2.5% loss threshold) or None.
    """
    if len(returns) < 20:
        return None

    sorted_returns = sorted(returns)
    index = int((1 - confidence) * len(sorted_returns))
    return round(sorted_returns[index], 4)


# ── Statistical Models ─────────────────────────────────────────────────────────

def compute_beta(asset_returns: list[float], benchmark_returns: list[float]) -> dict:
    """
    Compute beta using Ordinary Least Squares (OLS) regression.

    Beta = Cov(asset, benchmark) / Var(benchmark)

    Args:
        asset_returns: List of asset daily returns
        benchmark_returns: List of benchmark daily returns (same length)

    Returns:
        Dictionary with beta, alpha (Jensen's), R-squared, and standard error.
    """
    if len(asset_returns) != len(benchmark_returns):
        return {"error": "Return series must be the same length"}
    if len(asset_returns) < 30:
        return {"error": "Fewer than 30 observations — low confidence result", "n": len(asset_returns)}

    n = len(asset_returns)
    mean_x = sum(benchmark_returns) / n
    mean_y = sum(asset_returns) / n

    cov_xy = sum((benchmark_returns[i] - mean_x) * (asset_returns[i] - mean_y) for i in range(n)) / (n - 1)
    var_x = sum((benchmark_returns[i] - mean_x) ** 2 for i in range(n)) / (n - 1)

    if var_x == 0:
        return {"error": "Zero variance in benchmark — cannot compute beta"}

    beta = cov_xy / var_x
    alpha = mean_y - beta * mean_x

    # R-squared
    y_hat = [alpha + beta * x for x in benchmark_returns]
    ss_res = sum((asset_returns[i] - y_hat[i]) ** 2 for i in range(n))
    ss_tot = sum((asset_returns[i] - mean_y) ** 2 for i in range(n))
    r_squared = 1 - (ss_res / ss_tot) if ss_tot != 0 else 0

    # Standard error of beta
    s_squared = ss_res / (n - 2)
    se_beta = math.sqrt(s_squared / ((n - 1) * var_x)) if var_x != 0 else None

    return {
        "beta": round(beta, 4),
        "alpha_annualized": round(alpha * 252, 4),
        "r_squared": round(r_squared, 4),
        "standard_error": round(se_beta, 4) if se_beta else None,
        "n_observations": n,
        "interpretation": (
            f"For every 1% move in the benchmark, the asset historically moves {round(beta, 2)}%. "
            f"The regression explains {round(r_squared * 100, 1)}% of return variance (R²)."
        ),
    }


def compute_correlation(series_a: list[float], series_b: list[float]) -> dict:
    """
    Compute Pearson correlation coefficient between two return series.

    Args:
        series_a: First return series
        series_b: Second return series (same length)

    Returns:
        Dictionary with correlation, R-squared, and interpretation.
    """
    if len(series_a) != len(series_b) or len(series_a) < 10:
        return {"error": "Series must be same length and at least 10 observations"}

    n = len(series_a)
    mean_a = sum(series_a) / n
    mean_b = sum(series_b) / n

    cov = sum((series_a[i] - mean_a) * (series_b[i] - mean_b) for i in range(n)) / (n - 1)
    std_a = math.sqrt(sum((x - mean_a) ** 2 for x in series_a) / (n - 1))
    std_b = math.sqrt(sum((x - mean_b) ** 2 for x in series_b) / (n - 1))

    if std_a == 0 or std_b == 0:
        return {"error": "Zero standard deviation in one series"}

    corr = cov / (std_a * std_b)

    return {
        "correlation": round(corr, 4),
        "r_squared": round(corr ** 2, 4),
        "n_observations": n,
        "interpretation": (
            "Strong positive" if corr > 0.7
            else "Moderate positive" if corr > 0.3
            else "Weak/no correlation" if corr > -0.3
            else "Moderate negative" if corr > -0.7
            else "Strong negative"
        ),
    }


def compute_skewness_kurtosis(returns: list[float]) -> dict:
    """
    Compute skewness and excess kurtosis of return distribution.
    Used to assess if returns are normally distributed.

    Args:
        returns: List of returns

    Returns:
        Dictionary with skewness, kurtosis, and normality flag.
    """
    if len(returns) < 20:
        return {"error": "Need at least 20 observations"}

    n = len(returns)
    mean = sum(returns) / n
    variance = sum((r - mean) ** 2 for r in returns) / n
    std = math.sqrt(variance)

    if std == 0:
        return {"error": "Zero standard deviation"}

    # Skewness
    skew = sum(((r - mean) / std) ** 3 for r in returns) / n

    # Excess kurtosis (normal distribution has kurtosis = 3, excess = 0)
    kurt = sum(((r - mean) / std) ** 4 for r in returns) / n - 3

    return {
        "skewness": round(skew, 4),
        "excess_kurtosis": round(kurt, 4),
        "n_observations": n,
        "normality_flag": (
            "Approximately normal" if abs(skew) < 0.5 and abs(kurt) < 1
            else "Moderately non-normal — fat tails or asymmetry present"
            if abs(skew) < 1 and abs(kurt) < 3
            else "Highly non-normal — significant tail risk or skew"
        ),
        "interpretation": (
            f"Skew = {round(skew, 2)} ({'left-tail heavy (more big losses)' if skew < -0.5 else 'right-tail heavy (more big gains)' if skew > 0.5 else 'near-symmetric'}). "
            f"Excess kurtosis = {round(kurt, 2)} ({'fat tails — extreme events more likely than normal distribution predicts' if kurt > 1 else 'thin tails — extreme events less likely than normal'})."
        ),
    }


# ── Econometric Tools (for Macro Quant Modeler) ────────────────────────────────

def simple_linear_regression(x: list[float], y: list[float], x_label: str = "X", y_label: str = "Y") -> dict:
    """
    Run a simple OLS linear regression: Y = alpha + beta * X + error

    Args:
        x: Independent variable values
        y: Dependent variable values
        x_label: Label for the independent variable (for interpretation)
        y_label: Label for the dependent variable (for interpretation)

    Returns:
        Dictionary with regression coefficients, R², p-value, and interpretation.
    """
    if len(x) != len(y):
        return {"error": "X and Y must be the same length"}
    if len(x) < 10:
        return {"error": "Need at least 10 observations for regression"}

    n = len(x)
    mean_x = sum(x) / n
    mean_y = sum(y) / n

    ss_xy = sum((x[i] - mean_x) * (y[i] - mean_y) for i in range(n))
    ss_xx = sum((x[i] - mean_x) ** 2 for i in range(n))

    if ss_xx == 0:
        return {"error": "No variance in X — regression not possible"}

    beta = ss_xy / ss_xx
    alpha = mean_y - beta * mean_x

    # Residuals and R²
    y_hat = [alpha + beta * xi for xi in x]
    residuals = [y[i] - y_hat[i] for i in range(n)]
    ss_res = sum(r ** 2 for r in residuals)
    ss_tot = sum((y[i] - mean_y) ** 2 for i in range(n))
    r_squared = 1 - (ss_res / ss_tot) if ss_tot != 0 else 0

    # Standard error and t-statistic for beta
    se_squared = ss_res / (n - 2)
    se_beta = math.sqrt(se_squared / ss_xx)
    t_stat = beta / se_beta if se_beta != 0 else None

    # Approximate p-value using t-distribution (two-tailed, df = n-2)
    # Using a simple approximation for the p-value
    p_value_approx = None
    if t_stat is not None and n > 2:
        df = n - 2
        # Approximate p-value: if |t| > 2, p < 0.05 (rough rule of thumb)
        abs_t = abs(t_stat)
        if abs_t > 3.0:
            p_value_approx = "< 0.01 (highly significant)"
        elif abs_t > 2.0:
            p_value_approx = "< 0.05 (significant)"
        elif abs_t > 1.65:
            p_value_approx = "< 0.10 (marginally significant)"
        else:
            p_value_approx = "> 0.10 (not statistically significant)"

    return {
        "alpha_intercept": round(alpha, 6),
        "beta_slope": round(beta, 6),
        "r_squared": round(r_squared, 4),
        "n_observations": n,
        "t_statistic": round(t_stat, 4) if t_stat else None,
        "p_value_approx": p_value_approx,
        "standard_error_beta": round(se_beta, 6),
        "interpretation": (
            f"For each 1-unit increase in {x_label}, {y_label} changes by {round(beta, 4)} units. "
            f"R² = {round(r_squared * 100, 1)}% — the model explains {round(r_squared * 100, 1)}% "
            f"of variation in {y_label}. {p_value_approx or 'Significance not computed.'}"
        ),
        "warning": "Low confidence — fewer than 30 observations" if n < 30 else None,
    }


def compute_yield_spread(short_rate: float, long_rate: float) -> dict:
    """
    Compute yield curve spread and its signal.

    Args:
        short_rate: Short-term rate (e.g., 3-month or 2-year yield)
        long_rate: Long-term rate (e.g., 10-year yield)

    Returns:
        Dictionary with spread value and recession signal interpretation.
    """
    spread_bps = round((long_rate - short_rate) * 100, 1)

    signal = (
        "Deeply inverted — historically high recession probability (Estrella-Mishkin model)"
        if spread_bps < -100
        else "Inverted — elevated recession risk"
        if spread_bps < 0
        else "Flat — transitioning; elevated but not alarming risk"
        if spread_bps < 50
        else "Positive slope — normal; growth-positive environment"
    )

    return {
        "short_rate": short_rate,
        "long_rate": long_rate,
        "spread_bps": spread_bps,
        "inverted": spread_bps < 0,
        "signal": signal,
    }


def compute_z_score(current_value: float, historical_values: list[float]) -> dict:
    """
    Compute the z-score of a current value vs its historical distribution.
    Used to assess how extreme a reading is relative to history.

    Args:
        current_value: Current reading of an indicator
        historical_values: Historical readings (30+ observations recommended)

    Returns:
        Dictionary with z-score, percentile approximation, and interpretation.
    """
    if len(historical_values) < 10:
        return {"error": "Need at least 10 historical observations"}

    mean = sum(historical_values) / len(historical_values)
    variance = sum((x - mean) ** 2 for x in historical_values) / len(historical_values)
    std = math.sqrt(variance)

    if std == 0:
        return {"z_score": 0, "error": "No variance in historical data"}

    z = (current_value - mean) / std

    # Approximate percentile from z-score
    abs_z = abs(z)
    if abs_z > 3.0:
        pct_label = "Extreme (>99th or <1st percentile)"
    elif abs_z > 2.0:
        pct_label = "Very elevated (>97.5th or <2.5th percentile)"
    elif abs_z > 1.5:
        pct_label = "Elevated (>93rd or <7th percentile)"
    elif abs_z > 1.0:
        pct_label = "Above/below average (>84th or <16th percentile)"
    else:
        pct_label = "Near historical average"

    return {
        "current_value": current_value,
        "historical_mean": round(mean, 4),
        "historical_std": round(std, 4),
        "z_score": round(z, 2),
        "percentile_label": pct_label,
        "n_observations": len(historical_values),
        "interpretation": (
            f"Current value of {current_value} is {abs(round(z, 2))} standard deviations "
            f"{'above' if z > 0 else 'below'} the historical mean of {round(mean, 4)}. "
            f"{pct_label}."
        ),
    }


# ── Chart Renderers (no API calls — pure computation) ─────────────────────────

def render_drawdown_chart(
    prices: list[float],
    dates: list[str] = None,
    width: int = 55,
    top_n: int = 3,
    threshold_pct: float = 3.0,
) -> str:
    """
    Render a stacked price + drawdown chart showing peak-to-trough episodes.

    Two sparkline rows:
      Price    — normalized price path (low bar = lowest price, high bar = highest)
      Drawdown — drawdown depth at each point (low bar = no drawdown, high bar = deep drawdown)

    Followed by a table of the top N deepest drawdown episodes with peak price,
    trough price, depth %, and recovery time.

    Args:
        prices:         Closing price series (chronological, oldest first).
        dates:          Corresponding ISO date strings (optional — uses index if None).
        width:          Sparkline character width.
        top_n:          Number of deepest episodes to annotate.
        threshold_pct:  Minimum drawdown (%) to qualify as an episode (default 3%).

    Returns:
        Multi-line string enclosed in a ``` code block.
    """
    BLOCKS = "▁▂▃▄▅▆▇█"

    if not prices or len(prices) < 4:
        return "[Drawdown chart: need at least 4 price observations]"

    n = len(prices)

    # ── Compute running peak and drawdown series ───────────────────────────────
    running_peak = prices[0]
    running_peak_idx = 0
    dd_series = []      # drawdown % at index i  (0 or negative)
    peak_val_series = []  # running peak value at index i
    peak_idx_series = []  # running peak index at index i

    for i, p in enumerate(prices):
        if p >= running_peak:
            running_peak = p
            running_peak_idx = i
        dd = (p - running_peak) / running_peak * 100 if running_peak > 0 else 0.0
        dd_series.append(dd)
        peak_val_series.append(running_peak)
        peak_idx_series.append(running_peak_idx)

    # ── Identify drawdown episodes ─────────────────────────────────────────────
    threshold = -abs(threshold_pct)
    episodes = []
    i = 0
    while i < n:
        if dd_series[i] < threshold:
            ep_peak_idx = peak_idx_series[i]
            ep_peak_val = peak_val_series[i]
            ep_trough_val = prices[i]
            ep_trough_idx = i
            j = i + 1
            while j < n and dd_series[j] < threshold:
                if prices[j] < ep_trough_val:
                    ep_trough_val = prices[j]
                    ep_trough_idx = j
                j += 1
            depth = (ep_trough_val - ep_peak_val) / ep_peak_val * 100
            recovery_periods = (j - ep_trough_idx) if j < n else (n - 1 - ep_trough_idx)
            episodes.append({
                "peak_idx":   ep_peak_idx,
                "peak_val":   ep_peak_val,
                "trough_idx": ep_trough_idx,
                "trough_val": ep_trough_val,
                "depth":      depth,
                "recovery_periods": recovery_periods,
                "ongoing":    j >= n,
            })
            i = j
        else:
            i += 1

    # ── Down-sample to width ───────────────────────────────────────────────────
    step = max(1, n // width)
    p_sampled  = prices[::step][:width]
    dd_sampled = [abs(v) for v in dd_series[::step][:width]]  # flip sign for bar height

    # Price sparkline
    plo, phi = min(p_sampled), max(p_sampled)
    if phi == plo:
        price_chars = "▄" * len(p_sampled)
    else:
        price_chars = "".join(
            BLOCKS[min(int((v - plo) / (phi - plo) * 7), 7)]
            for v in p_sampled
        )

    # Drawdown sparkline (high bar = deep drawdown)
    dd_max = max(dd_sampled) if dd_sampled else 0.0
    if dd_max == 0:
        dd_chars = "▁" * len(dd_sampled)
    else:
        dd_chars = "".join(
            BLOCKS[min(int(v / dd_max * 7), 7)]
            for v in dd_sampled
        )

    # ── Date range label ───────────────────────────────────────────────────────
    def fmt(idx):
        if dates and 0 <= idx < len(dates):
            return dates[idx]
        return f"t={idx}"

    date_range = f"  ({fmt(0)} → {fmt(n - 1)})" if dates else ""

    # ── Compose output ─────────────────────────────────────────────────────────
    lines = [
        "```",
        f"Price & Drawdowns{date_range}",
        "",
        f"Price    {price_chars}  ${round(plo, 0):.0f}–${round(phi, 0):.0f}",
        f"Drawdown {dd_chars}  0%–{round(dd_max, 1)}%",
        "",
    ]

    # Top N episodes by depth
    top = sorted(episodes, key=lambda e: e["depth"])[:top_n]
    if top:
        lines.append("Deepest Drawdown Episodes:")
        for rank, ep in enumerate(top, 1):
            rec = (
                f"Still open ({ep['recovery_periods']} periods since trough)"
                if ep["ongoing"]
                else f"Recovered in {ep['recovery_periods']} periods"
            )
            lines.append(
                f"  #{rank}  Peak ${round(ep['peak_val'], 2)} ({fmt(ep['peak_idx'])}) → "
                f"Trough ${round(ep['trough_val'], 2)} ({fmt(ep['trough_idx'])}) → "
                f"{round(ep['depth'], 1)}%  |  {rec}"
            )
    else:
        lines.append(f"No drawdown episodes exceeding {threshold_pct}% found.")

    lines.append("```")
    return "\n".join(lines)


def render_sparkline(
    values: list[float],
    width: int = 60,
    label: str = "",
) -> str:
    """
    Render a Unicode block-character sparkline from a series of values.

    Returns a single line of Unicode chars (▁▂▃▄▅▆▇█) scaled to the data range,
    suitable for embedding in a Markdown code block.  Works in both the web viewer
    and pandoc/XeLaTeX PDF (Liberation Mono supports U+2581–U+2588).

    Args:
        values: Ordered series (e.g., closing prices, rolling volatility).
        width:  Maximum number of characters.  If len(values) > width the series
                is down-sampled by taking every N-th observation.
        label:  Optional prefix shown before the sparkline.

    Returns:
        A formatted string with the sparkline and its min/max annotation,
        ready to be pasted verbatim inside a ``` code block.
    """
    BLOCKS = "▁▂▃▄▅▆▇█"

    if not values or len(values) < 2:
        return "[Sparkline: insufficient data]"

    step = max(1, len(values) // width)
    sampled = values[::step][:width]

    lo, hi = min(sampled), max(sampled)
    if hi == lo:
        chars = "▄" * len(sampled)
    else:
        chars = "".join(
            BLOCKS[min(int((v - lo) / (hi - lo) * 7), 7)]
            for v in sampled
        )

    prefix = f"{label}  " if label else ""
    return (
        f"```\n"
        f"{prefix}{chars}\n"
        f"     low: {round(lo, 2)}   high: {round(hi, 2)}   n={len(values)}\n"
        f"```"
    )


def render_bar_chart(
    labels: list[str],
    values: list[float],
    title: str = "",
    width: int = 22,
    unit: str = "%",
) -> str:
    """
    Render a compact horizontal bar chart (supports positive and negative values).

    Each bar is proportional to the maximum absolute value in the series.
    Positive bars use '█', negative bars use '░' to distinguish direction.

    Args:
        labels: Row labels (e.g., quarter names like "Q1'26").
        values: Numeric values for each row.
        title:  Optional chart title.
        width:  Maximum bar length in characters.
        unit:   Unit string appended after each value (default "%").

    Returns:
        A multi-line string enclosed in a ``` code block, ready to embed.
    """
    if not labels or not values or len(labels) != len(values):
        return "[Bar chart: mismatched or empty input]"

    max_abs = max(abs(v) for v in values) or 1.0
    max_label_len = max(len(l) for l in labels)

    lines = ["```"]
    if title:
        lines.append(title)
        lines.append("─" * (max_label_len + width + 14))

    for label, val in zip(labels, values):
        bar_len = max(1, int(abs(val) / max_abs * width)) if val != 0 else 0
        bar = ("█" if val >= 0 else "░") * bar_len
        sign = "+" if val > 0 else ""
        lines.append(f"{label:>{max_label_len}} │ {bar:<{width}} {sign}{round(val, 1)}{unit}")

    lines.append("```")
    return "\n".join(lines)


def render_histogram(
    values: list[float],
    bins: int = 12,
    width: int = 30,
    title: str = "Return Distribution",
    unit: str = "%",
    scale: float = 100.0,
) -> str:
    """
    Render an ASCII histogram of a return distribution.

    Args:
        values:  List of returns (as decimals, e.g., [-0.02, 0.01, ...]).
        bins:    Number of histogram bins.
        width:   Maximum bar width in characters.
        title:   Chart title.
        unit:    Unit label shown on the x-axis bins.
        scale:   Multiplier to convert raw values to display units (100 → percentages).

    Returns:
        A multi-line string enclosed in a ``` code block.
    """
    if len(values) < 10:
        return "[Histogram: fewer than 10 observations]"

    scaled = [v * scale for v in values]
    lo, hi = min(scaled), max(scaled)
    bin_width = (hi - lo) / bins if hi != lo else 1.0

    counts = [0] * bins
    for v in scaled:
        idx = min(int((v - lo) / bin_width), bins - 1)
        counts[idx] += 1

    max_count = max(counts) or 1
    mean_v = sum(scaled) / len(scaled)

    lines = ["```", title, ""]
    for i, count in enumerate(counts):
        bin_lo = lo + i * bin_width
        bin_hi = bin_lo + bin_width
        bar_len = max(1, int(count / max_count * width)) if count else 0
        bar = "█" * bar_len
        mean_marker = " ← mean" if bin_lo <= mean_v < bin_hi else ""
        lines.append(
            f"{bin_lo:>+6.1f}{unit} to {bin_hi:>+6.1f}{unit} │ {bar:<{width}} ({count}){mean_marker}"
        )
    lines.append(f"\n  n={len(values)}, mean={round(mean_v, 2)}{unit}")
    lines.append("```")
    return "\n".join(lines)


# ── Candlestick + drawdown chart (SVG, deterministic — not LLM-pasted) ──────────
# These are injected into the report directly from main.py using OHLCV bars from
# get_historical_ohlcv_polygon(). SVG is used (not a Unicode sparkline) because a
# candlestick is inherently 2-D; WeasyPrint renders inline <svg> natively, so no
# plotting dependency (matplotlib/mplfinance) is needed.

def _ms_to_date(ms: int) -> str:
    return datetime.datetime.utcfromtimestamp(ms / 1000).date().isoformat()


def detect_drawdowns(
    dates: list[str],
    closes: list[float],
    top_n: int = 5,
    min_depth: float = 0.05,
) -> list[dict]:
    """
    Identify peak-to-recovery drawdown episodes from a close-price series.

    A drawdown opens when price falls below a running peak and closes when price
    recovers to that peak (or the series ends, → "ongoing"). For each episode we
    record peak/trough/recovery dates, depth (%), and how long recovery took.

    Args:
        dates:     Ordered "YYYY-MM-DD" strings, aligned with `closes`.
        closes:    Ordered close prices.
        top_n:     Return the N deepest episodes.
        min_depth: Ignore episodes shallower than this (e.g. 0.05 = 5%).

    Returns:
        List of episode dicts (deepest first), each with peak/trough/recovery
        dates & prices, `depth` (negative fraction), `decline_days`,
        `recovery_days` (None if ongoing), `underwater_days`, and `recovered`.
    """
    n = len(closes)
    if n < 2 or len(dates) != n:
        return []

    def _d(s: str) -> datetime.date:
        return datetime.date.fromisoformat(s)

    episodes: list[dict] = []
    peak_i = 0
    i = 1
    while i < n:
        if closes[i] >= closes[peak_i]:
            peak_i = i
            i += 1
            continue
        # Below the peak — walk forward to the trough and (maybe) recovery.
        trough_i = i
        j = i
        while j < n and closes[j] < closes[peak_i]:
            if closes[j] < closes[trough_i]:
                trough_i = j
            j += 1
        recovered = j < n
        depth = (closes[trough_i] - closes[peak_i]) / closes[peak_i]
        end_i = j if recovered else n - 1
        episodes.append({
            "peak_date": dates[peak_i], "peak": round(closes[peak_i], 2),
            "trough_date": dates[trough_i], "trough": round(closes[trough_i], 2),
            "recovery_date": dates[j] if recovered else None,
            "depth": round(depth, 4),
            "decline_days": (_d(dates[trough_i]) - _d(dates[peak_i])).days,
            "recovery_days": (_d(dates[j]) - _d(dates[trough_i])).days if recovered else None,
            "underwater_days": (_d(dates[end_i]) - _d(dates[peak_i])).days,
            "recovered": recovered,
        })
        if not recovered:
            break
        peak_i = j
        i = j + 1

    episodes = [e for e in episodes if e["depth"] <= -abs(min_depth)]
    episodes.sort(key=lambda e: e["depth"])  # most negative (deepest) first
    return episodes[:top_n]


def _xml_escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def render_candlestick_svg(
    bars: list[dict],
    title: str = "",
    drawdowns: Optional[list[dict]] = None,
    width: int = 760,
    height: int = 420,
    max_candles: int = 130,
) -> str:
    """
    Render an OHLC candlestick chart as a standalone SVG string, with the major
    drawdown episodes shaded and annotated (depth + recovery time).

    Args:
        bars:        Polygon-style OHLCV bars (dicts with t/o/h/l/c; t = ms epoch),
                     in ascending date order.
        title:       Chart title.
        drawdowns:   Output of detect_drawdowns(); the deepest few are highlighted.
        max_candles: Bars are aggregated into at most this many candles for legible
                     bodies (drawdown overlays still use the true dates).

    Returns:
        An `<svg>…</svg>` string (raw HTML block) ready to embed in the PDF markdown.
        Returns "" if there is insufficient data.
    """
    def _bar_date(b: dict) -> str:
        if b.get("date"):
            return str(b["date"])[:10]
        return _ms_to_date(b["t"])

    bars = [b for b in bars
            if all(k in b for k in ("o", "h", "l", "c")) and ("t" in b or b.get("date"))]
    if len(bars) < 2:
        return ""

    # Aggregate to keep candle bodies readable (open=first, high=max, low=min, close=last).
    n = len(bars)
    group = max(1, math.ceil(n / max_candles))
    candles: list[dict] = []
    for k in range(0, n, group):
        chunk = bars[k:k + group]
        candles.append({
            "start": _bar_date(chunk[0]),
            "end": _bar_date(chunk[-1]),
            "o": float(chunk[0]["o"]),
            "h": max(float(c["h"]) for c in chunk),
            "l": min(float(c["l"]) for c in chunk),
            "c": float(chunk[-1]["c"]),
        })
    m = len(candles)
    end_dates = [c["end"] for c in candles]

    # Geometry.
    left, right, top, bottom = 58, 16, 44, 52
    plot_w = width - left - right
    plot_h = height - top - bottom
    lo = min(c["l"] for c in candles)
    hi = max(c["h"] for c in candles)
    pad = (hi - lo) * 0.04 or 1.0
    lo -= pad
    hi += pad

    def x_of(idx: float) -> float:
        return left + (idx + 0.5) / m * plot_w

    def y_of(price: float) -> float:
        return top + (hi - price) / (hi - lo) * plot_h

    def date_to_idx(date_str: str) -> int:
        # First candle whose end-date is >= the target date (clamped).
        for idx, ed in enumerate(end_dates):
            if ed >= date_str:
                return idx
        return m - 1

    body_w = max(1.2, plot_w / m * 0.62)
    parts: list[str] = []
    parts.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'preserveAspectRatio="xMidYMid meet" '
        f'style="display:block;width:100%;height:auto;max-width:{width}px" '
        f'font-family="Liberation Sans, Arial, sans-serif">'
    )
    parts.append(f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>')
    if title:
        parts.append(
            f'<text x="{left}" y="24" font-size="14" font-weight="bold" '
            f'fill="#222">{_xml_escape(title)}</text>'
        )

    # Y gridlines + price labels.
    for g in range(5):
        price = lo + (hi - lo) * g / 4
        y = y_of(price)
        parts.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{left + plot_w}" y2="{y:.1f}" '
            f'stroke="#e6e6e6" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{left - 6}" y="{y + 3:.1f}" font-size="9" text-anchor="end" '
            f'fill="#777">${price:,.0f}</text>'
        )

    # Drawdown shading + annotations (top 3 deepest, to avoid clutter).
    amber = "#ff7f0e"
    label_rows = 0
    for dd in (drawdowns or [])[:3]:
        p_idx = date_to_idx(dd["peak_date"])
        t_idx = date_to_idx(dd["trough_date"])
        r_idx = date_to_idx(dd["recovery_date"]) if dd.get("recovery_date") else m - 1
        x0 = x_of(p_idx) - body_w / 2
        x1 = x_of(r_idx) + body_w / 2
        parts.append(
            f'<rect x="{x0:.1f}" y="{top}" width="{max(1.0, x1 - x0):.1f}" height="{plot_h}" '
            f'fill="{amber}" fill-opacity="0.10"/>'
        )
        # Marker line at the trough.
        xt = x_of(t_idx)
        parts.append(
            f'<line x1="{xt:.1f}" y1="{top}" x2="{xt:.1f}" y2="{top + plot_h}" '
            f'stroke="{amber}" stroke-width="1" stroke-dasharray="3,3" stroke-opacity="0.6"/>'
        )
        rec = (f'{dd["recovery_days"]}d to recover'
               if dd.get("recovered") else "not yet recovered")
        label = f'{dd["depth"] * 100:.1f}% · {rec}'
        ly = top + 12 + label_rows * 14
        label_rows += 1
        parts.append(
            f'<text x="{xt + 3:.1f}" y="{ly:.1f}" font-size="9" fill="#b35900">'
            f'{_xml_escape(label)}</text>'
        )

    # Candles.
    for idx, c in enumerate(candles):
        xc = x_of(idx)
        up = c["c"] >= c["o"]
        color = "#2ca02c" if up else "#d62728"
        parts.append(
            f'<line x1="{xc:.1f}" y1="{y_of(c["h"]):.1f}" x2="{xc:.1f}" '
            f'y2="{y_of(c["l"]):.1f}" stroke="{color}" stroke-width="1"/>'
        )
        y_open, y_close = y_of(c["o"]), y_of(c["c"])
        by = min(y_open, y_close)
        bh = max(1.0, abs(y_close - y_open))
        parts.append(
            f'<rect x="{xc - body_w / 2:.1f}" y="{by:.1f}" width="{body_w:.1f}" '
            f'height="{bh:.1f}" fill="{color}"/>'
        )

    # X date labels (first, mid, last).
    for idx in (0, m // 2, m - 1):
        parts.append(
            f'<text x="{x_of(idx):.1f}" y="{top + plot_h + 16}" font-size="9" '
            f'text-anchor="middle" fill="#777">{_xml_escape(end_dates[idx])}</text>'
        )
    # Legend.
    parts.append(
        f'<text x="{left}" y="{height - 8}" font-size="9" fill="#999">'
        f'Green = up period · Red = down period · Amber band = major drawdown '
        f'(peak→recovery)</text>'
    )
    parts.append('</svg>')
    return "".join(parts)
