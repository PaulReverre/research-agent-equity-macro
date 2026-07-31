"""
main.py — FastAPI entry point for the Stock Research Agent System.

Serves:
  GET  /          → Web form (web/index.html)
  POST /research  → Submit a research request (equity or macro)
  GET  /reports   → List past reports
  GET  /health    → Health check endpoint (used by Cloud Run)

Pipeline orchestration is done in Python — each agent is called explicitly
in the correct sequence, with outputs passed between steps. This ensures
agents actually run rather than an LLM just describing what it would do.

For scheduled runs:
  Cloud Scheduler calls POST /scheduled with no body.
  The endpoint runs analysis on all tickers/topics in config.yaml.
"""

import os
import re
import uuid
import datetime
import asyncio
import logging
import random
import yaml
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request, BackgroundTasks
from fastapi.responses import HTMLResponse, JSONResponse

# ── Suppress known-benign SDK warnings ────────────────────────────────────────
# The google-genai SDK logs a warning via logger 'google_genai.types' whenever
# .text is accessed on a response that contains function_call parts. This is
# normal ADK behaviour during tool-call processing (the ADK inspects intermediate
# function_call events internally). The warning is harmless — tool execution and
# final text responses are handled correctly — but it fills Cloud Run logs with
# noise on every agent step that uses tools. Suppress at WARNING level; ERROR and
# above from this logger are still visible.
logging.getLogger("google_genai.types").setLevel(logging.ERROR)

# "Failed to detach context" + GeneratorExit tracebacks come from opentelemetry's
# context management during ADK async-generator cleanup. They are harmless ADK
# internals — pipeline results are unaffected. Silence at the source logger so
# neither the message nor its exc_info traceback reaches Cloud Run logs.
logging.getLogger("opentelemetry.context").setLevel(logging.CRITICAL)

# ── Load configuration ─────────────────────────────────────────────────────────

_CONFIG_PATH = Path(__file__).parent / "config.yaml"
with open(_CONFIG_PATH) as f:
    CONFIG = yaml.safe_load(f)

# ── Initialize Google Cloud ────────────────────────────────────────────────────

import vertexai
_PROJECT_ID = os.environ.get("GOOGLE_CLOUD_PROJECT") or CONFIG["google_cloud"]["project_id"]
_REGION = CONFIG["google_cloud"]["region"]
_MODEL_REGION = CONFIG["google_cloud"].get("model_region", "global")
_BUCKET = os.environ.get("REPORTS_BUCKET") or CONFIG["google_cloud"]["reports_bucket"]
vertexai.init(project=_PROJECT_ID, location=_MODEL_REGION)

# Tell google-genai SDK (used internally by google-adk) to use Vertex AI,
# not the Gemini Developer API. Without these, the ADK looks for a GOOGLE_API_KEY
# and fails — Vertex AI uses service account auth instead.
# model_region must be "global" for Gemini 3.x models.
os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "1"
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", _MODEL_REGION)

# ── Initialize FastAPI ─────────────────────────────────────────────────────────

app = FastAPI(
    title="FinResearchAgent",
    description="Buy-side equity and macro research powered by Vertex AI",
    version="1.0.0",
)

# ── In-flight run deduplication ────────────────────────────────────────────────
# Tracks "{report_type}:{topic_lower}" keys for pipelines currently running.
# Prevents duplicate runs when a browser retries after a dropped connection.
_active_run_topics: set[str] = set()

# ── Per-run status store ────────────────────────────────────────────────────────
# Tracks live pipeline status for GET /status/{run_id} polling.
# In-memory: fast for same-instance polls (typical case on Cloud Run).
# Also written to GCS so a different instance can serve the status response
# if Cloud Run routes the poll to a different container.
_run_status: dict[str, dict] = {}


def _status_gcs_key(run_id: str) -> str:
    return f"status/{run_id}.json"


def _write_status_gcs(run_id: str, payload: dict) -> None:
    """Write a small status JSON to GCS — fire-and-forget, never raises."""
    try:
        import json
        from google.cloud import storage as _gcs
        client = _gcs.Client()
        bucket = client.bucket(_BUCKET)
        blob   = bucket.blob(_status_gcs_key(run_id))
        blob.upload_from_string(json.dumps(payload), content_type="application/json")
    except Exception as exc:
        logger.warning("[%s] Could not write status to GCS: %s", run_id, exc)


def _read_status_gcs(run_id: str) -> dict | None:
    """Read status JSON from GCS. Returns None if not found."""
    try:
        import json
        from google.cloud import storage as _gcs
        client = _gcs.Client()
        bucket = client.bucket(_BUCKET)
        blob   = bucket.blob(_status_gcs_key(run_id))
        if not blob.exists():
            return None
        return json.loads(blob.download_as_text())
    except Exception:
        return None


def _update_status(run_id: str, stage: str, pct: int, extra: dict | None = None) -> None:
    """Update in-memory status and persist to GCS. Called during pipeline execution."""
    payload = {
        **(_run_status.get(run_id) or {}),
        "status": "running",
        "stage":  stage,
        "pct":    pct,
        **(extra or {}),
    }
    _run_status[run_id] = payload
    _write_status_gcs(run_id, payload)

# ── Import agents and tools ────────────────────────────────────────────────────

from agents.team import (
    research_orchestrator,
    data_harvester,
    # TODO(dead-code, LOW): fundamental_analyst is the legacy monolithic agent —
    # imported here and defined in team.py but never invoked (replaced by the
    # _market/_financials split). Remove the import, the team.py definition,
    # and _FUNDAMENTAL_ANALYST_TIMEOUT together in a cleanup pass.
    fundamental_analyst,
    fundamental_analyst_market,
    fundamental_analyst_financials,
    context_processor,
    competitive_analyst,
    risk_analyst,
    valuation_analyst,
    quant_modeler_equity,
    earnings_quality_agent,
    earnings_call_analyst,
    industry_research_agent,
    report_compiler,
    macro_data_agent,
    macro_source_validator,
    macro_mode_detector,
    macro_signal_agent,
    macro_analyst,
    quant_modeler_macro,
    macro_report_compiler,
    fact_checker,
    review_agent,
)
from tools.storage import save_report, save_run_metadata, list_reports, save_latex_report, save_pdf_report
from tools.deep_research import run_deep_research, parse_synthesis_document
from tools.news_api import get_company_news_newsapi, get_topic_news_newsapi
from tools.openfigi_data import get_figi_mapping
from tools.worldbank_data import get_worldbank_macro_snapshot
from tools.oecd_data import get_oecd_leading_indicators, get_oecd_economic_outlook
from tools.stock_data import get_commodity_prices_alpha
from tools.polygon_data import get_forex_snapshot_polygon, get_historical_ohlcv_polygon
from tools.twelve_data import get_daily_prices_twelve
from tools.quant_tools import detect_drawdowns, render_candlestick_svg
from tools.debug_report import (
    RunStats,
    create_run_stats,
    record_agent_start,
    record_agent_complete,
    count_analyst_placeholders,
    generate_debug_report,
    save_debug_report,
    format_cost_summary,
    SEARCH_TOOL_NAMES,
    _is_placeholder,
)

_MAX_REVIEW_PASSES = CONFIG.get("review", {}).get("max_passes", 3)

_TIMEOUTS = CONFIG.get("timeouts", {})
_DEFAULT_TIMEOUT                 = _TIMEOUTS.get("default",                       720)  # 12 min
_DATA_HARVESTER_TIMEOUT          = _TIMEOUTS.get("data_harvester",               720)  # 12 min
_MACRO_DATA_AGENT_TIMEOUT        = _TIMEOUTS.get("macro_data_agent",             540)  # 9 min
_EARNINGS_QUALITY_TIMEOUT        = _TIMEOUTS.get("earnings_quality",             360)  # 6 min
_EARNINGS_CALL_TIMEOUT           = _TIMEOUTS.get("earnings_call_analyst",         180)  # 3 min (1 search only)
_INDUSTRY_RESEARCH_TIMEOUT       = _TIMEOUTS.get("industry_research_agent",        360)  # 6 min (2 structured + 3 web)
_COMPETITIVE_ANALYST_TIMEOUT     = _TIMEOUTS.get("competitive_analyst",          480)  # 8 min
_FUNDAMENTAL_ANALYST_TIMEOUT     = _TIMEOUTS.get("fundamental_analyst",          720)  # 12 min (legacy)
_FUNDAMENTAL_MARKET_TIMEOUT      = _TIMEOUTS.get("fundamental_analyst_market",   360)  # 6 min (split)
_FUNDAMENTAL_FINANCIALS_TIMEOUT  = _TIMEOUTS.get("fundamental_analyst_financials", 720)  # 12 min (split)
_RISK_ANALYST_TIMEOUT            = _TIMEOUTS.get("risk_analyst",                 720)  # 12 min
_VALUATION_ANALYST_TIMEOUT       = _TIMEOUTS.get("valuation_analyst",            720)  # 12 min
_QUANT_EQUITY_TIMEOUT            = _TIMEOUTS.get("quant_modeler_equity",         480)  # 8 min
_QUANT_MACRO_TIMEOUT             = _TIMEOUTS.get("quant_modeler_macro",          540)  # 9 min
_MACRO_ANALYST_TIMEOUT           = _TIMEOUTS.get("macro_analyst",                480)  # 8 min
_MACRO_SOURCE_VALIDATOR_TIMEOUT  = _TIMEOUTS.get("macro_source_validator",        300)  # 5 min
_MODE_DETECTOR_TIMEOUT           = _TIMEOUTS.get("mode_detector",                 30)  # 30s
_DEEP_RESEARCH_TIMEOUT           = _TIMEOUTS.get("deep_research",                 600)  # 10 min
_SIGNAL_AGENT_TIMEOUT            = _TIMEOUTS.get("signal_agent",                  180)  # 3 min
_CONTEXT_PROCESSOR_TIMEOUT       = _TIMEOUTS.get("context_processor",            300)  # 5 min

# ── Vertex AI concurrency / rate-limit settings ────────────────────────────────
# Free trial accounts have low QPM quotas. _AGENT_SEMAPHORE limits how many
# agent calls can be in flight simultaneously. On free tier, set max_parallel_agents
# to 1–2. On a paid account you can raise this to 5+ for full parallelism.
_CONCURRENCY_CFG = CONFIG.get("concurrency", {})
_MAX_PARALLEL_AGENTS = _CONCURRENCY_CFG.get("max_parallel_agents", 2)
_AGENT_SEMAPHORE = asyncio.Semaphore(_MAX_PARALLEL_AGENTS)
_MAX_RATE_LIMIT_RETRIES = _CONCURRENCY_CFG.get("max_rate_limit_retries", 6)

# ── Structured logging ──────────────────────────────────────────────────────────
# Explicitly configure the "finresearch" logger so all INFO+ messages appear in
# Cloud Run logs. Without this, uvicorn's dictConfig() sets the root logger to
# WARNING level, which silently drops all logger.info() calls — pipeline
# milestones, agent start/complete events, and data-gathering status vanish.
# Setting propagate=False prevents uvicorn's root-logger configuration from
# filtering our messages after module import.
logger = logging.getLogger("finresearch")
logger.setLevel(logging.INFO)
logger.propagate = False  # bypass root logger (uvicorn sets it to WARNING)
if not logger.handlers:
    _console_handler = logging.StreamHandler()
    _console_handler.setLevel(logging.INFO)
    _console_handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(_console_handler)

# ── Dedicated thread pool for structured data gathering (Phase 2A) ───────────────
# The default asyncio executor on Cloud Run (2 vCPU) has only ~6 threads. With 18+
# parallel API calls, tasks queue instead of running concurrently. 20 workers
# ensures all data-gathering calls run in true parallel, cutting phase time by ~60%.
from concurrent.futures import ThreadPoolExecutor
_DATA_EXECUTOR = ThreadPoolExecutor(max_workers=20, thread_name_prefix="data-api")


# ── Helper: Load the web form HTML ────────────────────────────────────────────

def _load_web_form() -> str:
    html_path = Path(__file__).parent / "web" / "index.html"
    return html_path.read_text()


# ── Helper: Load Google AI API key from Secret Manager ───────────────────────

def _get_google_ai_api_key() -> str | None:
    """
    Load the Gemini Developer API key from Secret Manager.
    Secret name: "google-ai-api-key" (already created in GCP Secret Manager).
    Cloud Run injects the secret as env var GOOGLE_AI_API_KEY via --set-secrets.
    Used exclusively by the Deep Research agent — all other agents use Vertex AI.
    """
    try:
        from tools.http_client import get_api_key
        return get_api_key("GOOGLE_AI_API_KEY", "google-ai-api-key", required=False) or None
    except Exception as exc:
        logger.warning("Could not load 'google-ai-api-key' from Secret Manager: %s", exc)
        return None


# ── Startup secrets validation ─────────────────────────────────────────────────

def _validate_secrets_at_startup() -> None:
    """
    Log which API keys are present or missing at container boot time.

    Called once at module load. Does NOT raise — missing keys degrade gracefully
    (each tool returns an error dict). This makes it easy to spot config issues
    in Cloud Run logs without needing to trigger a full pipeline run.
    """
    required_keys = {
        "FINNHUB_API_KEY":          "Finnhub (primary price/financials)",
        "FMP_API_KEY":              "Financial Modeling Prep (deep financials)",
        "ALPHA_VANTAGE_KEY":        "Alpha Vantage (supplemental price/overview)",
        "FRED_API_KEY":             "FRED (macro data series)",
        "POLYGON_API_KEY":          "Polygon.io (sector/ticker details/sector fix)",
        "CORE_API_KEY":             "CORE academic papers API",
        "SEMANTIC_SCHOLAR_API_KEY": "Semantic Scholar (optional fallback)",
        "REPORTS_BUCKET":           "GCS reports storage bucket",
        "GOOGLE_CLOUD_PROJECT":     "GCP project ID",
        "google-ai-api-key":        "Gemini Developer API key (Deep Research agent only)",
        # Optional — tools degrade gracefully if absent
        "TWELVE_DATA_KEY":          "[optional] Twelve Data — daily prices, forex, cross-asset (free: twelvedata.com/register)",
        "EIA_API_KEY":              "[optional] EIA — energy prices, petroleum/gas inventories (free: eia.gov/opendata/register.php)",
        "BLS_API_KEY":              "[optional] BLS — higher rate limit for employment/CPI data (free: data.bls.gov/registrationEngine)",
    }
    present, missing = [], []
    for env_var, description in required_keys.items():
        if os.environ.get(env_var):
            present.append(f"  [OK]      {env_var} — {description}")
        else:
            missing.append(f"  [MISSING] {env_var} — {description}")

    logger.info("[STARTUP] API Key Validation:")
    for line in present:
        logger.info(line)
    for line in missing:
        logger.warning(line)
    if missing:
        logger.warning("[STARTUP] %d key(s) missing — some features may degrade.", len(missing))
    else:
        logger.info("[STARTUP] All API keys present.")
    logger.info(
        "[STARTUP] Canadian data sources (Bank of Canada Valet, Statistics Canada WDS, "
        "SEDAR+ via EDGAR 40-F/20-F) are free and keyless — always available for "
        "TSX/TSXV tickers."
    )


# Run once at import time (executes when Cloud Run starts the container)
_validate_secrets_at_startup()


# ── Core agent runner ──────────────────────────────────────────────────────────

async def _run_agent(agent, message: str, label: str, run_id: str,
                     timeout_seconds: int = None,
                     run_stats: RunStats = None) -> str:
    """
    Run a single ADK agent with the given message and return its text output.

    Each call creates its own session so agents are fully independent.
    Progress is logged with the run_id and label for Cloud Run log filtering.

    Rate limiting: a module-level asyncio.Semaphore (_AGENT_SEMAPHORE) limits how
    many agents can call Vertex AI simultaneously. This prevents 429 quota errors
    on free trial GCP accounts. Configured via config.yaml → concurrency.max_parallel_agents.

    Retry logic: 429 RESOURCE_EXHAUSTED errors are caught and retried with
    exponential backoff using full jitter (up to _MAX_RATE_LIMIT_RETRIES attempts).
    Full jitter avoids the thundering-herd problem when multiple agents back off
    simultaneously. On a permanent failure after all retries, a placeholder string
    is returned so the pipeline continues rather than crashing.

    timeout_seconds: hard wall-clock limit per attempt. On timeout the pipeline
    continues with a placeholder string — no data is lost that was already
    gathered by Python before this call.

    run_stats: optional RunStats instance. If provided, per-agent timing and
    retry/timeout counts are recorded for the debug report.
    """
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types as genai_types

    timeout = timeout_seconds if timeout_seconds is not None else _DEFAULT_TIMEOUT
    content = genai_types.Content(
        role="user",
        parts=[genai_types.Part(text=message)],
    )

    # ── Stats tracking counters ────────────────────────────────────────────────
    timeout_count = 0
    rate_limit_count = 0
    attempt_count = 0

    # ── Cost tracking (populated by _collect, read after each attempt) ────────
    # _usage accumulates across ALL attempts (retries + timeouts) so the reported
    # cost reflects total Vertex AI spend for this agent slot, not just the last run.
    _agent_model = getattr(agent, "model", "") or ""
    _usage: dict = {"input_tokens": 0, "output_tokens": 0, "search_calls": 0}
    # Shared mutable container so the timeout handler can read the last
    # usage_metadata even after _collect() is cancelled by asyncio.wait_for.
    _last_meta: dict = {"meta": None}

    # Record agent start in RunStats (before retry loop)
    if run_stats is not None:
        record_agent_start(run_stats, label)

    last_exception = None
    for attempt in range(_MAX_RATE_LIMIT_RETRIES):
        attempt_count = attempt + 1

        # Back off before retrying (skip wait on first attempt)
        # Full jitter: wait = random(0, base) to avoid thundering-herd when multiple
        # agents retry simultaneously. Capped at 4 minutes per retry.
        if attempt > 0:
            base = min(180, (2 ** (attempt - 1)) * 15)
            wait = min(240, base + random.uniform(0, base))
            logger.warning(
                "[%s] Rate-limit backoff for %s: attempt %d/%d, waiting %.0fs...",
                run_id, label, attempt + 1, _MAX_RATE_LIMIT_RETRIES, wait,
            )
            await asyncio.sleep(wait)

        # Acquire the semaphore — blocks if _MAX_PARALLEL_AGENTS are already running.
        # Released automatically when the 'async with' block exits (success or error).
        async with _AGENT_SEMAPHORE:
            session_service = InMemorySessionService()
            runner = Runner(
                agent=agent,
                app_name=CONFIG["google_cloud"]["service_name"],
                session_service=session_service,
            )
            # Include attempt number in session_id so retries get fresh sessions
            session_id = f"session-{run_id}-{label}-{attempt}"
            await session_service.create_session(
                app_name=CONFIG["google_cloud"]["service_name"],
                user_id="system",
                session_id=session_id,
            )

            logger.info(
                "[%s] Starting: %s%s", run_id, label,
                f" (retry {attempt})" if attempt > 0 else "",
            )

            def _extract_usage(um) -> None:
                """Accumulate token counts from a usage_metadata object into _usage.

                Uses += so tokens from every attempt (including timed-out and
                rate-limited retries) are summed into the total for this agent slot.
                Each attempt uses a fresh Vertex AI session, so usage_metadata
                always starts from 0 — safe to add without risk of double-counting.
                """
                if um is None:
                    return
                _usage["input_tokens"] += (
                    getattr(um, "prompt_token_count", 0) or 0
                )
                _usage["output_tokens"] += (
                    getattr(um, "candidates_token_count", 0) or 0
                )

            async def _collect() -> str:
                # Collect text from every model response event (not just is_final_response).
                # Some agents (data-harvester, quant-equity) produce their text in
                # intermediate turns that also contain function_call parts — the ADK marks
                # the final turn as is_final_response() even when that final event has no
                # text parts (e.g. when the runner hits max tool-use steps).  By accumulating
                # text from all model turns we capture that output rather than silently losing
                # it and returning an empty string downstream.
                #
                # Priority: if the final event itself has text, use ONLY that text (avoids
                # prepending intermediate narration to working agents whose full output is
                # always in the final event).  If the final event has no text, fall back to
                # whatever was accumulated from earlier model turns.
                intermediate_text: list[str] = []
                # _last_usage_meta: tracks the most recent cumulative usage_metadata
                # for this attempt. Also written into _last_meta["meta"] so the
                # outer timeout handler can read it if this coroutine is cancelled.
                _last_usage_meta = None
                # Note: _usage is NOT reset here — tokens accumulate across all
                # attempts so timed-out and rate-limited runs are counted too.
                logger.info("[%s] %s: Connecting to Vertex AI...", run_id, label)
                async for event in runner.run_async(
                    user_id="system",
                    session_id=session_id,
                    new_message=content,
                ):
                    # ── Token usage tracking ───────────────────────────────────────
                    # Keep the most recent usage_metadata — it is cumulative in
                    # Gemini streaming and represents the full run total.
                    um = getattr(event, "usage_metadata", None)
                    if um is not None:
                        _last_usage_meta = um
                        _last_meta["meta"] = um  # sync to outer scope for timeout handler

                    if hasattr(event, "content") and event.content and event.content.parts:
                        parts = event.content.parts
                        for part in parts:
                            fc = getattr(part, "function_call", None)
                            if fc:
                                logger.debug("[%s] %s calling tool: %s", run_id, label, fc.name)
                                # Count Vertex AI grounded search calls for cost tracking
                                if fc.name in SEARCH_TOOL_NAMES:
                                    _usage["search_calls"] += 1

                        # Accumulate text from model response events (skip pure tool
                        # responses which carry only function_response parts).
                        has_fn_response = any(
                            getattr(p, "function_response", None) is not None for p in parts
                        )
                        if not has_fn_response:
                            for part in parts:
                                if getattr(part, "text", None):
                                    intermediate_text.append(part.text)

                    if event.is_final_response():
                        _extract_usage(_last_usage_meta)
                        # Prefer the final event's own text (normal case for all working agents).
                        if event.content and event.content.parts:
                            final_text_parts = [
                                p.text for p in event.content.parts
                                if getattr(p, "text", None)
                            ]
                            if final_text_parts:
                                return "\n".join(final_text_parts)
                        # Final event had no text — fall back to intermediate accumulation.
                        # This recovers output when the runner stops mid-sequence (e.g. max
                        # tool-use steps reached) before a dedicated text-only final turn.
                        if intermediate_text:
                            logger.info(
                                "[%s] %s: final event had no text — using %d intermediate chunk(s)",
                                run_id, label, len(intermediate_text),
                            )
                        _extract_usage(_last_usage_meta)
                        return "\n".join(filter(None, intermediate_text))
                # Generator exhausted without a final response event
                _extract_usage(_last_usage_meta)
                return "\n".join(filter(None, intermediate_text))

            try:
                result = await asyncio.wait_for(_collect(), timeout=timeout)
                if not result.strip():
                    # ADK returned a final event with no text parts — treat as a
                    # non-retryable error so the pipeline gets a descriptive placeholder
                    # rather than silently propagating an empty string downstream.
                    logger.warning("[%s] %s returned empty response — treating as error", run_id, label)
                    result = (
                        f"[EMPTY RESPONSE: {label} returned no text content from the model. "
                        f"Output unavailable — pipeline continued with partial data.]"
                    )
                from tools.debug_report import cost_for_model as _cost_fn
                _agent_cost = _cost_fn(
                    _agent_model,
                    _usage["input_tokens"],
                    _usage["output_tokens"],
                    _usage["search_calls"],
                )
                logger.info(
                    "[%s] Completed: %s (%d chars | in:%d out:%d tok | %d searches | ~$%.4f)",
                    run_id, label, len(result),
                    _usage["input_tokens"], _usage["output_tokens"],
                    _usage["search_calls"], _agent_cost,
                )
                if run_stats is not None:
                    record_agent_complete(
                        run_stats, label, result,
                        timeout_count, rate_limit_count, attempt_count,
                        model=_agent_model,
                        input_tokens=_usage["input_tokens"],
                        output_tokens=_usage["output_tokens"],
                        search_calls=_usage["search_calls"],
                    )
                return result

            except asyncio.TimeoutError:
                timeout_count += 1
                # Capture whatever tokens were consumed before the timeout.
                # _last_meta["meta"] is updated inside _collect() on every event,
                # so it holds the last-seen usage_metadata even though _collect()
                # was cancelled — giving us partial token counts for cost tracking.
                _extract_usage(_last_meta["meta"])
                from tools.debug_report import cost_for_model as _cost_fn
                _agent_cost = _cost_fn(
                    _agent_model,
                    _usage["input_tokens"],
                    _usage["output_tokens"],
                    _usage["search_calls"],
                )
                logger.warning(
                    "[%s] TIMEOUT: %s exceeded %ds (timeout #%d, ~$%.4f consumed so far) — continuing pipeline.",
                    run_id, label, timeout, timeout_count, _agent_cost,
                )
                result = (
                    f"[AGENT TIMEOUT: {label} did not complete within {timeout}s. "
                    f"Output unavailable — pipeline continued.]"
                )
                if run_stats is not None:
                    record_agent_complete(
                        run_stats, label, result,
                        timeout_count, rate_limit_count, attempt_count,
                        model=_agent_model,
                        input_tokens=_usage["input_tokens"],
                        output_tokens=_usage["output_tokens"],
                        search_calls=_usage["search_calls"],
                    )
                return result

            except Exception as e:
                err_str = str(e)
                is_rate_limit = "429" in err_str or "RESOURCE_EXHAUSTED" in err_str
                is_http_error = "HTTP Error" in err_str or "HTTPError" in err_str
                # INVALID_ARGUMENT (400) from the Vertex AI model API is typically
                # transient when 6 agents start simultaneously (race/connection issue).
                # Pattern: different agents fail with "model —, 0 tokens" each run.
                # Retry once with backoff — the request succeeds on the second attempt.
                is_invalid_argument = "INVALID_ARGUMENT" in err_str

                if is_rate_limit and attempt < _MAX_RATE_LIMIT_RETRIES - 1:
                    last_exception = e
                    rate_limit_count += 1
                    logger.warning(
                        "[%s] Rate limit (429) on %s (attempt %d/%d) — will retry",
                        run_id, label, attempt + 1, _MAX_RATE_LIMIT_RETRIES,
                    )
                    # Semaphore released here (exit 'async with'), then loop retries
                    continue

                if is_invalid_argument and attempt < _MAX_RATE_LIMIT_RETRIES - 1:
                    last_exception = e
                    rate_limit_count += 1
                    logger.warning(
                        "[%s] INVALID_ARGUMENT (400) on %s (attempt %d/%d) — likely transient, will retry",
                        run_id, label, attempt + 1, _MAX_RATE_LIMIT_RETRIES,
                    )
                    continue

                if is_http_error:
                    # HTTP errors from tool calls (404 = EDGAR concept not found,
                    # 503 = API temporarily down, etc.) are non-retryable but also
                    # non-fatal — return a placeholder so the pipeline continues with
                    # partial data rather than crashing the entire run.
                    logger.warning("[%s] HTTP error on %s: %s — returning placeholder", run_id, label, err_str)
                    result = (
                        f"[HTTP ERROR: {label} encountered {err_str}. "
                        f"Output unavailable — pipeline continued with partial data.]"
                    )
                    if run_stats is not None:
                        record_agent_complete(run_stats, label, result,
                                              timeout_count, rate_limit_count, attempt_count)
                    return result

                # All other errors (auth failures, SDK errors, etc.) — return placeholder
                # so the pipeline continues with partial data instead of crashing.
                # Log the full traceback so diagnostic errors (e.g., 'Context variable not
                # found' in data-harvester) reveal the exact ADK source line on the next run.
                import traceback as _tb
                logger.error("[%s] Unexpected error on %s (attempt %d): %s", run_id, label, attempt+1, err_str)
                logger.error("[%s] Full traceback for %s:\n%s", run_id, label, _tb.format_exc())
                result = (
                    f"[ERROR: {label} failed with unexpected error: {err_str}. "
                    f"Output unavailable — pipeline continued with partial data.]"
                )
                if run_stats is not None:
                    record_agent_complete(run_stats, label, result,
                                          timeout_count, rate_limit_count, attempt_count)
                return result

    # All retries exhausted on rate-limit errors — return placeholder so pipeline continues
    logger.warning(
        "[%s] All %d retries exhausted for %s (persistent rate limit) — returning placeholder",
        run_id, _MAX_RATE_LIMIT_RETRIES, label,
    )
    result = (
        f"[RATE LIMIT: {label} hit Vertex AI quota after {_MAX_RATE_LIMIT_RETRIES} retries. "
        f"Output unavailable. To fix: increase Vertex AI quota in GCP Console or reduce "
        f"config.yaml → concurrency.max_parallel_agents.]"
    )
    if run_stats is not None:
        record_agent_complete(run_stats, label, result,
                              timeout_count, rate_limit_count, attempt_count)
    return result


# ── Structured data pre-gathering ─────────────────────────────────────────────

async def _gather_structured_data(ticker: str, run_id: str) -> tuple:
    """
    Directly call all structured data APIs in parallel and return a tuple of:
      (structured_text: str, company_name: str, exch_info: dict)

    structured_text is a formatted text block ready to pass to LLM agents.
    company_name is the full legal name (e.g., "Apple Inc.") extracted from
    Polygon or Finnhub — used by agents for web searches instead of the ticker.
    exch_info is the detect_exchange() result (exchange, is_canadian, per-API
    ticker formats) — used by the pipeline to label sources and slice sections.

    Canadian tickers (TSX/TSXV): Finnhub/FMP use ".TO"/".V" formats, Alpha
    Vantage uses ".TRT"/".TRV", Polygon is skipped (US-only), SEC EDGAR XBRL
    facts are replaced by SEDAR+/EDGAR-40F filings plus Bank of Canada and
    Statistics Canada macro snapshots. See api_coverage_canada.md.

    Data sources (all REST-based, Cloud Run compatible):
      Group 1a — Finnhub:        price, historical OHLCV, financials, key metrics,
                                 earnings history, analyst ratings (60 calls/min free)
      Group 1b — FMP:            income statement, balance sheet, cash flow,
                                 key metrics, analyst estimates (250 calls/day free)
      Group 1c — Alpha Vantage:  current price, company overview, income
                                 statement, EPS (25 calls/day; kept as supplement)
      Group 1d — Polygon.io:     ticker details (company name, sector/SIC code),
                                 historical OHLCV fallback, recent news
                                 (free tier, unlimited calls, 15-min delay)
      Group 2  — SEC EDGAR:      recent filings, specific financial facts,
                                 insider transactions (free, rate-limited 10 req/s)

    yfinance was removed: Yahoo Finance blocks Google Cloud Run IP addresses.
    Short interest was removed: no reliable free API source exists.
    Analyst ratings: fetched from Finnhub; if unavailable, agents use web search.
    """
    import json as _json
    from functools import partial
    from tools.finnhub_data import (
        get_quote_finnhub, get_historical_prices_finnhub, get_financials_finnhub,
        get_key_metrics_finnhub, get_earnings_finnhub, get_analyst_ratings_finnhub,
    )
    from tools.fmp_data import (
        get_income_statement_fmp, get_balance_sheet_fmp, get_cash_flow_fmp,
        get_key_metrics_fmp, get_analyst_estimates_fmp,
    )
    from tools.stock_data import (
        get_current_price_alpha, get_company_overview_alpha,
        get_income_statement_alpha, get_earnings_per_share_alpha,
    )
    from tools.sec_filings import get_recent_filings, get_specific_fact, get_insider_transactions
    from tools.polygon_data import (
        get_ticker_details_polygon, get_historical_ohlcv_polygon, get_recent_news_polygon,
    )
    from tools.ticker_utils import detect_exchange
    from tools.sedar_data import get_sedar_recent_filings
    from tools.boc_data import get_boc_macro_snapshot
    from tools.statcan_data import get_statcan_macro_snapshot

    loop = asyncio.get_running_loop()
    _sd_t0 = datetime.datetime.utcnow()
    _update_status(run_id, "Step 1 — Gathering market data from 18+ APIs…", 5)

    # ── Exchange detection: route US vs Canadian (TSX/TSXV) tickers ────────────
    # detect_exchange() may call Polygon/Finnhub to resolve plain tickers, so it
    # runs in the executor like every other blocking API call.
    exch_info = await loop.run_in_executor(_DATA_EXECUTOR, detect_exchange, ticker)
    is_canadian = exch_info.get("is_canadian", False)
    if is_canadian:
        logger.info("[%s] Canadian ticker detected — using TSX data sources "
                    "(exchange=%s, finnhub=%s, fmp=%s, av=%s; Polygon/EDGAR-us-gaap skipped)",
                    run_id, exch_info["exchange"], exch_info["finnhub_ticker"],
                    exch_info["fmp_ticker"], exch_info["av_ticker"])
    fh_ticker  = exch_info.get("finnhub_ticker", ticker)
    fmp_ticker = exch_info.get("fmp_ticker", ticker)
    av_ticker  = exch_info.get("av_ticker", ticker)
    pg_ticker  = exch_info.get("polygon_ticker", ticker)

    logger.info("[%s] STEP 1a: Gathering structured data (18+ APIs in parallel — Finnhub, FMP, AV, Polygon, EDGAR)...", run_id)

    # ── Groups 1a–1d: Launch all parallel API groups at once ──────────────────
    # _DATA_EXECUTOR (20 workers) ensures all 18 calls run in true parallel;
    # the default executor on Cloud Run 2-vCPU has only ~6 threads and would queue.

    # ── Group 1a: Finnhub (primary price/history/fundamentals) ────────────────
    finnhub_labels = [
        "price_finnhub",
        "historical_prices_2y_weekly_finnhub",
        "financials_finnhub",
        "key_metrics_finnhub",
        "earnings_finnhub",
        "analyst_ratings_finnhub",
    ]
    finnhub_coros = [
        loop.run_in_executor(_DATA_EXECUTOR, get_quote_finnhub,             fh_ticker),
        loop.run_in_executor(_DATA_EXECUTOR, get_historical_prices_finnhub, fh_ticker),
        loop.run_in_executor(_DATA_EXECUTOR, get_financials_finnhub,        fh_ticker),
        loop.run_in_executor(_DATA_EXECUTOR, get_key_metrics_finnhub,       fh_ticker),
        loop.run_in_executor(_DATA_EXECUTOR, get_earnings_finnhub,          fh_ticker),
        loop.run_in_executor(_DATA_EXECUTOR, get_analyst_ratings_finnhub,   fh_ticker),
    ]

    # ── Group 1b: FMP (deep financials + valuation metrics) ───────────────────
    fmp_labels = [
        "income_statement_fmp",
        "balance_sheet_fmp",
        "cash_flow_fmp",
        "key_metrics_fmp",
        "analyst_estimates_fmp",
    ]
    fmp_coros = [
        loop.run_in_executor(_DATA_EXECUTOR, get_income_statement_fmp,   fmp_ticker),
        loop.run_in_executor(_DATA_EXECUTOR, get_balance_sheet_fmp,      fmp_ticker),
        loop.run_in_executor(_DATA_EXECUTOR, get_cash_flow_fmp,          fmp_ticker),
        loop.run_in_executor(_DATA_EXECUTOR, get_key_metrics_fmp,        fmp_ticker),
        loop.run_in_executor(_DATA_EXECUTOR, get_analyst_estimates_fmp,  fmp_ticker),
    ]

    # ── Group 1c: Alpha Vantage (supplement / cross-check) ────────────────────
    av_labels = [
        "current_price_av",
        "company_overview_av",
        "income_statement_av",
        "eps_av",
    ]
    av_coros = [
        loop.run_in_executor(_DATA_EXECUTOR, get_current_price_alpha,      av_ticker),
        loop.run_in_executor(_DATA_EXECUTOR, get_company_overview_alpha,   av_ticker),
        loop.run_in_executor(_DATA_EXECUTOR, get_income_statement_alpha,   av_ticker),
        loop.run_in_executor(_DATA_EXECUTOR, get_earnings_per_share_alpha, av_ticker),
    ]

    # ── Group 1d: Polygon.io (ticker details + sector fix + news) ─────────────
    # get_ticker_details_polygon: company name, SIC code, sector, description, exchange
    # — this is the PRIMARY fix for the "sector not found" problem.
    polygon_labels = [
        "ticker_details_polygon",
        "historical_ohlcv_polygon",
        "recent_news_polygon",
    ]
    if pg_ticker:
        polygon_coros = [
            loop.run_in_executor(_DATA_EXECUTOR, get_ticker_details_polygon,   pg_ticker),
            loop.run_in_executor(_DATA_EXECUTOR, get_historical_ohlcv_polygon, pg_ticker),
            loop.run_in_executor(_DATA_EXECUTOR, get_recent_news_polygon,      pg_ticker),
        ]
    else:
        # Polygon covers US exchanges only. Querying the bare Canadian ticker
        # would silently return the US listing of a DIFFERENT company in
        # collision cases (e.g., CNR = Core Natural Resources, not CN Rail).
        polygon_coros = []

    # Launch all parallel groups simultaneously
    all_results = await asyncio.gather(
        *finnhub_coros, *fmp_coros, *av_coros, *polygon_coros,
        return_exceptions=True,
    )

    # Phase 1D: Log any exceptions from the gather so they appear in Cloud Run logs
    all_labels = finnhub_labels + fmp_labels + av_labels + polygon_labels
    for _lbl, _res in zip(all_labels, all_results):
        if isinstance(_res, Exception):
            logger.warning("[%s] Data gather exception in %s: %s", run_id, _lbl, _res)

    # Unpack results by group
    n_fh, n_fmp, n_av = len(finnhub_labels), len(fmp_labels), len(av_labels)
    finnhub_results = all_results[:n_fh]
    fmp_results     = all_results[n_fh:n_fh + n_fmp]
    av_results      = all_results[n_fh + n_fmp:n_fh + n_fmp + n_av]
    polygon_results = all_results[n_fh + n_fmp + n_av:]
    if not polygon_coros:
        # Canadian ticker — Polygon skipped; emit explicit per-section notes so
        # analysts see the gap instead of silently missing sections.
        _pg_skip = {
            "error": "Polygon.io covers US exchanges only — skipped for "
                     f"{exch_info.get('exchange', 'Canadian')} ticker {ticker}",
            "source": "polygon",
        }
        polygon_results = [_pg_skip] * len(polygon_labels)

    # ── Group 2: Parallel — SEC EDGAR (US) or SEDAR+/BoC/StatCan (Canadian) ────
    # The _EDGAR_LOCK in sec_filings.py ensures the 0.11s inter-request delay is
    # respected even when calls run from multiple threads simultaneously.
    if is_canadian:
        # SEDAR+ replaces SEC EDGAR for Canadian issuers. The us-gaap XBRL
        # concept lookups (SBC/revenue/net income/LT debt) and Form 4 insider
        # transactions are skipped: foreign private issuers report under IFRS
        # and are exempt from Section 16, so those EDGAR endpoints 404.
        # BoC + StatCan macro snapshots join the same parallel batch.
        sec_calls = [
            ("sedar_recent_filings", lambda: get_sedar_recent_filings(ticker)),
            ("boc_snapshot",         get_boc_macro_snapshot),
            ("statcan_snapshot",     get_statcan_macro_snapshot),
        ]
    else:
        sec_calls = [
            ("sec_recent_filings",       lambda: get_recent_filings(ticker)),
            ("sec_sbc",                  lambda: get_specific_fact(ticker, "ShareBasedCompensation")),
            ("sec_revenue",              lambda: get_specific_fact(ticker, "Revenues")),
            ("sec_net_income",           lambda: get_specific_fact(ticker, "NetIncomeLoss")),
            ("sec_long_term_debt",       lambda: get_specific_fact(ticker, "LongTermDebt")),
            ("sec_insider_transactions", lambda: get_insider_transactions(ticker)),
        ]

    # Per-call timeout: 20s for single EDGAR requests; the Canadian snapshot
    # tools (BoC = 2 HTTP calls, StatCan = 3 HTTP calls, each with a 10s
    # socket timeout) run their sub-fetches sequentially and need headroom.
    _filings_call_timeout = 40 if is_canadian else 20

    async def _sec_call(sec_label: str, fn) -> tuple:
        try:
            result = await asyncio.wait_for(
                loop.run_in_executor(_DATA_EXECUTOR, fn),
                timeout=_filings_call_timeout,
            )
        except asyncio.TimeoutError:
            result = {"error": f"timeout after {_filings_call_timeout}s — "
                               f"{sec_label} source did not respond in time"}
        except Exception as e:
            result = {"error": str(e)}
        return sec_label, result

    sec_results = list(await asyncio.gather(
        *[_sec_call(lbl, fn) for lbl, fn in sec_calls]
    ))

    # ── Extract company name and sector from Polygon (primary source) ──────────
    company_name = ticker  # fallback: use ticker if name not resolvable
    sector_info = "Unknown"

    polygon_details_raw = polygon_results[0] if polygon_results else {}
    if not isinstance(polygon_details_raw, Exception) and isinstance(polygon_details_raw, dict):
        polygon_inner = polygon_details_raw.get("results", {})
        if isinstance(polygon_inner, dict):
            if polygon_inner.get("name"):
                company_name = polygon_inner["name"]
            if polygon_inner.get("sic_description"):
                sector_info = polygon_inner["sic_description"]

    # Fallback: try Finnhub quote result for company name
    if company_name == ticker:
        finnhub_quote_raw = finnhub_results[0] if finnhub_results else {}
        if not isinstance(finnhub_quote_raw, Exception) and isinstance(finnhub_quote_raw, dict):
            if finnhub_quote_raw.get("name"):
                company_name = finnhub_quote_raw["name"]

    # Fallback: try Alpha Vantage company overview for sector
    if sector_info == "Unknown":
        av_overview_raw = av_results[1] if len(av_results) > 1 else {}
        if not isinstance(av_overview_raw, Exception) and isinstance(av_overview_raw, dict):
            if av_overview_raw.get("Sector"):
                sector_info = av_overview_raw["Sector"]

    # ── Group 3: NewsAPI + OpenFIGI (run after company name resolved) ──────────
    # NewsAPI uses company_name for precise search; OpenFIGI maps ticker to FIGI.
    # Run in parallel as a second batch so company_name is already available.
    group3_labels = ["company_news_newsapi", "figi_mapping_openfigi"]
    group3_results = await asyncio.gather(
        loop.run_in_executor(
            _DATA_EXECUTOR,
            partial(get_company_news_newsapi, company_name, ticker,
                    include_canadian_outlets=is_canadian),
        ),
        loop.run_in_executor(
            _DATA_EXECUTOR,
            partial(get_figi_mapping, exch_info.get("base_ticker", ticker),
                    exch_info.get("openfigi_exch_code", "US")),
        ),
        return_exceptions=True,
    )

    _sd_elapsed = (datetime.datetime.utcnow() - _sd_t0).total_seconds()
    logger.info("[%s] STEP 1a: Data gathering complete (%.1fs) — Company: %s | Sector: %s",
                run_id, _sd_elapsed, company_name, sector_info)

    # ── Format all results into a labelled text block for the LLM ─────────────
    def _fmt(label, result):
        if isinstance(result, Exception):
            return f"## {label}\n[ERROR: {result}]\n"
        if isinstance(result, dict) and "error" in result and len(result) <= 3:
            return f"## {label}\n[ERROR: {result['error']}]\n"
        return f"## {label}\n```json\n{_json.dumps(result, indent=2, default=str)}\n```\n"

    lines = [
        f"# PRE-GATHERED STRUCTURED DATA FOR: {ticker.upper()}",
        f"# EXCHANGE: {exch_info.get('exchange', 'UNKNOWN')}"
        + ("  (Canadian listing — financials are reported in CAD unless noted)"
           if is_canadian else ""),
        f"# COMPANY NAME: {company_name}  ← AGENTS: USE THIS FOR WEB SEARCHES, NOT THE TICKER",
        f"# SECTOR / INDUSTRY: {sector_info}",
        f"# Fetched directly by Python from APIs — DO NOT re-call these data sources.",
        f"# Analyst ratings provided by Finnhub. If [ERROR], search the web for current consensus.\n",
    ]
    for label, result in zip(finnhub_labels, finnhub_results):
        lines.append(_fmt(label, result))
    for label, result in zip(fmp_labels, fmp_results):
        lines.append(_fmt(label, result))
    for label, result in zip(av_labels, av_results):
        lines.append(_fmt(label, result))
    for label, result in zip(polygon_labels, polygon_results):
        lines.append(_fmt(label, result))
    for label, result in sec_results:
        lines.append(_fmt(label, result))
    for label, result in zip(group3_labels, group3_results):
        lines.append(_fmt(label, result))

    structured_text = "\n".join(lines)
    logger.info("[%s] Structured data gathered (%d chars)", run_id, len(structured_text))
    return structured_text, company_name, exch_info


def _strip_fred_observations(series_dict: dict) -> dict:
    """Remove `observations` arrays from a get_multiple_series() result.

    Pre-gathered FRED data only needs the stats summary (current value, prior year,
    min/max/mean). Full observations are 5 years of daily data — ~1,260 rows per series
    — which creates severe context bloat (300-400K tokens for 19 series) and causes
    rate-limit retries. Agents can call get_series() directly for full history.
    """
    cleaned = {}
    for series_id, data in series_dict.items():
        if isinstance(data, dict):
            cleaned[series_id] = {k: v for k, v in data.items() if k != "observations"}
        else:
            cleaned[series_id] = data
    return cleaned


async def _gather_macro_data(run_id: str, topic: str = "") -> dict[str, str]:
    """
    Pre-fetch core macro background data for the macro pipeline.

    Returns a dict of {label: formatted_text} for use with _slice_macro_data().

    Data sources gathered in parallel:
      - FRED yield curve snapshot, recession indicators, FX rates, commodities,
        PMI, credit spreads (US background + global context)
      - World Bank cross-country macro snapshot (annual, 10 major economies)
      - OECD CLI + Economic Outlook projections (forward-looking)
      - IMF WEO projections (GDP, inflation, unemployment, current account)
      - ECB macro snapshot (policy rates, HICP, M3 — Eurozone)
      - Alpha Vantage commodity prices (WTI, Brent, gas, copper, wheat, corn)
      - Polygon FX snapshot (11 major pairs, previous-day close)
      - NewsAPI topic-specific news (if topic provided)
    """
    import json as _json
    from tools.macro_data import (
        get_yield_curve_snapshot, get_recession_indicators, get_multiple_series,
    )

    loop = asyncio.get_running_loop()
    logger.info("[%s] Gathering core macro data (FRED + WB + OECD + IMF + ECB + AV + Polygon + NewsAPI)...", run_id)

    # FRED FX series — 10 major currency pairs
    _FRED_FX_SERIES = [
        "DEXUSEU", "DEXJPUS", "DEXUSUK", "DTWEXBGS", "DEXSZUS",
        "DEXKOUS", "DEXINUS", "DEXMXUS", "DEXBZUS", "DEXCHUS",
    ]
    # FRED macro indicators — commodities, PMI, credit spreads
    _FRED_MACRO_SERIES = [
        "DCOILWTICO", "DCOILBRENTEU", "GOLDAMGBD228NLBM", "DHHNGSP",  # commodities
        "NAPM", "NMFBAI", "UMCSENT",  # leading indicators
        "BAMLH0A0HYM2", "BAMLC0A0CM",  # credit spreads
    ]

    # Build coroutines list — always include all sources
    coros = [
        loop.run_in_executor(_DATA_EXECUTOR, get_yield_curve_snapshot),
        loop.run_in_executor(_DATA_EXECUTOR, get_recession_indicators),
        loop.run_in_executor(_DATA_EXECUTOR, get_worldbank_macro_snapshot),
        loop.run_in_executor(_DATA_EXECUTOR, get_oecd_leading_indicators),
        loop.run_in_executor(_DATA_EXECUTOR, get_oecd_economic_outlook),
        loop.run_in_executor(_DATA_EXECUTOR, get_multiple_series, _FRED_FX_SERIES),
        loop.run_in_executor(_DATA_EXECUTOR, get_multiple_series, _FRED_MACRO_SERIES),
        loop.run_in_executor(_DATA_EXECUTOR, get_commodity_prices_alpha),
        loop.run_in_executor(_DATA_EXECUTOR, get_forex_snapshot_polygon),
    ]
    labels = [
        "yield_curve_snapshot",
        "recession_indicators",
        "worldbank_macro_snapshot",
        "oecd_leading_indicators",
        "oecd_economic_outlook",
        "fred_fx_rates",
        "fred_macro_indicators",
        "alpha_vantage_commodities",
        "polygon_fx_snapshot",
    ]

    # IMF WEO — try import; skip gracefully if module not yet deployed
    try:
        from tools.imf_data import get_imf_weo_snapshot
        coros.append(loop.run_in_executor(_DATA_EXECUTOR, get_imf_weo_snapshot))
        labels.append("imf_weo_snapshot")
    except ImportError:
        logger.warning("[%s] tools.imf_data not available — skipping IMF WEO", run_id)

    # ECB SDMX — try import; skip gracefully if module not yet deployed
    try:
        from tools.ecb_data import get_ecb_macro_snapshot
        coros.append(loop.run_in_executor(_DATA_EXECUTOR, get_ecb_macro_snapshot))
        labels.append("ecb_macro_snapshot")
    except ImportError:
        logger.warning("[%s] tools.ecb_data not available — skipping ECB data", run_id)

    # NewsAPI — conditional on topic
    if topic:
        coros.append(loop.run_in_executor(_DATA_EXECUTOR, get_topic_news_newsapi, topic))
        labels.append("topic_news_newsapi")

    results = await asyncio.gather(*coros, return_exceptions=True)

    # Build per-label formatted text dict
    _FRED_LABELS = {"fred_fx_rates", "fred_macro_indicators"}
    macro_sections: dict[str, str] = {}
    for label, result in zip(labels, results):
        if isinstance(result, Exception):
            macro_sections[label] = f"## {label}\n[ERROR: {result}]\n"
        else:
            # Strip raw observations from FRED series to prevent context bloat.
            # 5yr daily data = ~1,260 rows/series × 19 series ≈ 300-400K tokens.
            # Stats summary (current, prior year, min/max/mean) is sufficient for
            # pre-gathered context; agents can call get_series() for full history.
            if label in _FRED_LABELS and isinstance(result, dict):
                result = _strip_fred_observations(result)
            macro_sections[label] = (
                f"## {label}\n```json\n{_json.dumps(result, indent=2, default=str)}\n```\n"
            )

    total_chars = sum(len(v) for v in macro_sections.values())
    logger.info("[%s] Core macro data gathered (%d chars across %d sources)", run_id, total_chars, len(macro_sections))
    return macro_sections


# ── Compiler input sanitisation ───────────────────────────────────────────────

_PLACEHOLDER_PREFIXES_COMPILE = (
    "[AGENT TIMEOUT:", "[RATE LIMIT:", "[HTTP ERROR:", "[ERROR:", "[EMPTY RESPONSE:",
)

def _clean_for_compiler(label: str, output: str) -> str:
    """
    Replace error/timeout placeholders with a neutral note before they reach the
    report compiler. Passing raw placeholders to the compiler causes it to return
    0 output tokens — likely a model safety/coherence refusal when given malformed
    inputs. A clean note allows the compiler to skip the section gracefully.
    """
    if not output or any(output.strip().startswith(p) for p in _PLACEHOLDER_PREFIXES_COMPILE):
        return (
            f"[NOTE: {label} output was unavailable for this run "
            f"(agent timed out or errored). Omit this section from the final report "
            f"and note the gap in the Executive Summary.]"
        )
    return output


# ── Per-agent data slicing (Phase 2C) ──────────────────────────────────────────
# Each analyst receives only the structured-data sections relevant to their role.
# Reduces per-agent input tokens by 40–70% vs passing the full ~100 KB blob.

_ANALYST_SECTIONS: dict[str, list[str]] = {
    "fundamental-market": [
        # Price & market context
        "price_finnhub", "key_metrics_finnhub", "analyst_ratings_finnhub",
        "earnings_finnhub", "analyst_estimates_fmp",
        "current_price_av", "company_overview_av", "eps_av",
        "ticker_details_polygon", "recent_news_polygon",
        "company_news_newsapi", "figi_mapping_openfigi",
        # Financials — added for segment revenue & margin data needed in Section 2
        # (without this the agent searches the web for data that's already in the API)
        "income_statement_fmp",
    ],
    "fundamental-financials": [
        "financials_finnhub",  # quarterly data — complements FMP annual
        "income_statement_fmp", "balance_sheet_fmp", "cash_flow_fmp", "key_metrics_fmp",
        # income_statement_av removed — redundant with income_statement_fmp (FMP is more detailed)
        "sec_revenue", "sec_net_income", "sec_long_term_debt", "sec_sbc",
        # Canadian tickers only — sections absent for US runs are silently skipped
        # by _slice_structured_data(), so listing both sec_* and Canadian keys is safe.
        "sedar_recent_filings", "boc_snapshot", "statcan_snapshot",
    ],
    "competitive-analyst": [
        "ticker_details_polygon", "recent_news_polygon",
        "company_overview_av", "analyst_ratings_finnhub",
        "sec_recent_filings", "sedar_recent_filings", "company_news_newsapi",
        # Key metrics added — lets agent compare target company multiples without searching
        "key_metrics_finnhub", "key_metrics_fmp",
    ],
    "risk-analyst": [
        "key_metrics_finnhub", "financials_finnhub",
        "balance_sheet_fmp", "key_metrics_fmp",
        "sec_recent_filings", "sec_insider_transactions",
        "sedar_recent_filings", "boc_snapshot", "statcan_snapshot",
        "recent_news_polygon", "company_news_newsapi",
    ],
    "valuation-analyst": [
        "price_finnhub", "current_price_av",
        "historical_prices_2y_weekly_finnhub",
        # historical_ohlcv_polygon removed — duplicate of historical_prices_2y_weekly_finnhub
        "key_metrics_finnhub", "key_metrics_fmp",
        "analyst_estimates_fmp", "analyst_ratings_finnhub",
        "eps_av", "earnings_finnhub",
    ],
    "earnings-quality": [
        "financials_finnhub",
        "income_statement_fmp", "balance_sheet_fmp", "cash_flow_fmp",
        # income_statement_av kept here — earnings quality uses multi-source cross-checking
        "income_statement_av",
        "sec_sbc", "sec_revenue", "sec_net_income", "sec_insider_transactions",
    ],
}


# ── Per-agent macro data slicing ──────────────────────────────────────────────
# Each macro agent receives only the pre-gathered data sections relevant to its role.
# Prevents context bloat as new data sources (IMF, ECB, FX, commodities) are added.

_MACRO_AGENT_SECTIONS: dict[str, list[str]] = {
    # NOTE: "context-processor" is intentionally absent — it receives a compact manifest
    # via _macro_data_manifest() instead of full data, to avoid 700K+ token bloat.
    "macro-data-agent": [
        # Baseline context to know what's already gathered — NOT FX/commodities
        "yield_curve_snapshot", "recession_indicators",
        "worldbank_macro_snapshot", "oecd_leading_indicators", "oecd_economic_outlook",
        "imf_weo_snapshot", "topic_news_newsapi",
    ],
    "macro-analyst": [
        # Needs most data for comprehensive 8-section report
        "yield_curve_snapshot", "recession_indicators",
        "worldbank_macro_snapshot", "oecd_leading_indicators", "oecd_economic_outlook",
        "imf_weo_snapshot", "ecb_macro_snapshot",
        "fred_fx_rates", "fred_macro_indicators",
        "topic_news_newsapi",
    ],
    "quant-modeler-macro": [
        # Numerical data for regressions/models — NOT news, NOT World Bank (annual/lagged)
        "yield_curve_snapshot", "recession_indicators",
        "fred_fx_rates", "fred_macro_indicators",
        "ecb_macro_snapshot", "imf_weo_snapshot",
    ],
}


def _slice_macro_data(macro_data: dict, agent_key: str) -> str:
    """
    Filter the pre-gathered macro data dict by the agent's allowed sections.

    Args:
        macro_data: dict of {label: formatted_text} from _gather_macro_data()
        agent_key: Key into _MACRO_AGENT_SECTIONS (e.g., "macro-analyst")

    Returns:
        Formatted text block with only the relevant sections.
    """
    allowed = _MACRO_AGENT_SECTIONS.get(agent_key)
    if allowed is None:
        # Unknown agent — pass all data
        allowed = list(macro_data.keys())

    lines = [
        "# BACKGROUND MACRO DATA (pre-gathered by Python — DO NOT re-fetch)",
        "# Only sections relevant to your role are included below.\n",
    ]
    for label in allowed:
        if label in macro_data:
            lines.append(macro_data[label])
    return "\n".join(lines)


def _macro_data_manifest(macro_data: dict) -> str:
    """
    Returns a compact inventory of pre-gathered sections for the context processor.

    The context processor only needs to know WHICH sections are available (to identify gaps
    relative to the user's topic), not their full content. Full data is passed to downstream
    analysis agents via _slice_macro_data(). Passing the full data to the context processor
    caused 700K+ input tokens and consistent timeouts.
    """
    _SECTION_DESCRIPTIONS: dict[str, str] = {
        "yield_curve_snapshot":      "US Treasury yield curve (3M, 2Y, 5Y, 10Y, 30Y) + 2s10s and 3m10y spreads",
        "recession_indicators":      "FRED recession indicators: T10Y3M, Sahm Rule, UNRATE, PAYEMS, INDPRO, NFCI, STLFSI4",
        "worldbank_macro_snapshot":  "World Bank annual data: GDP growth, inflation, unemployment, current account, gov debt, trade — 10 major economies",
        "oecd_leading_indicators":   "OECD Composite Leading Indicators — 20 countries (monthly, 6-month horizon)",
        "oecd_economic_outlook":     "OECD GDP growth projections — major economies",
        "imf_weo_snapshot":          "IMF WEO forecasts: GDP, inflation, unemployment, current account — major economies",
        "ecb_macro_snapshot":        "ECB deposit rate, main refinancing rate, Eurozone HICP (headline + core), M3 money supply",
        "fred_fx_rates":             "FRED FX rates: EUR, JPY, GBP, CHF, KRW, INR, MXN, BRL, CNY, Trade-weighted USD",
        "fred_macro_indicators":     "FRED commodities (WTI, Brent, gold, gas), ISM Manufacturing + Services PMI, consumer sentiment, HY + IG credit spreads",
        "alpha_vantage_commodities": "AV monthly prices: WTI, Brent, natural gas, copper, wheat, corn (12-month history + YoY change)",
        "polygon_fx_snapshot":       "Polygon previous-day OHLC: 11 major currency pairs",
        "topic_news_newsapi":        "NewsAPI recent news articles for the topic",
    }
    available = [k for k in _SECTION_DESCRIPTIONS if k in macro_data]
    missing   = [k for k in _SECTION_DESCRIPTIONS if k not in macro_data]

    lines = [
        "# PRE-GATHERED MACRO DATA — AVAILABLE SECTIONS",
        "The following data sections are already gathered and will be passed to all downstream analysis agents.",
        "DO NOT search for any data already covered below. Focus tool calls on topic-specific gaps only.\n",
    ]
    for key in available:
        lines.append(f"- **{key}**: {_SECTION_DESCRIPTIONS[key]}")
    if missing:
        lines.append(f"\n_Sections not fetched this run (API failure or not applicable): {', '.join(missing)}_")
    return "\n".join(lines)


def _slice_structured_data(structured_data: str, include_sections: list[str]) -> str:
    """
    Extract only the specified ## sections from a structured_data block.
    The preamble (# header lines before the first ## section) is always preserved.
    Sections missing from structured_data are silently skipped.
    """
    # Split on "\n## " — first element is the preamble; rest are section blobs
    parts = structured_data.split("\n## ")
    preamble = parts[0]

    # Map section name → content (everything after the first newline in each blob)
    sections: dict[str, str] = {}
    for part in parts[1:]:
        nl = part.find("\n")
        if nl > 0:
            sections[part[:nl].strip()] = part[nl:]

    # Reassemble: preamble + only the requested sections (in the requested order)
    sliced = preamble
    for name in include_sections:
        if name in sections:
            sliced += f"\n## {name}{sections[name]}"
    return sliced


def _make_analyst_context(
    agent_key: str,
    ticker: str,
    company_name: str,
    run_id: str,
    structured_data: str,
    data_output: str,
    enriched_context_note: str,
) -> str:
    """Build a per-agent context string with only the relevant structured-data sections."""
    sections = _ANALYST_SECTIONS.get(agent_key, [])
    # TODO(token-efficiency, LOW): an agent_key missing from _ANALYST_SECTIONS
    # silently receives the FULL structured_data blob (100KB+ for large caps).
    # All current keys are covered; if a new analyst is added without a section
    # list, prefer failing loudly (or an explicit minimal default) over the
    # full-blob fallback.
    sliced = _slice_structured_data(structured_data, sections) if sections else structured_data
    return (
        f"EQUITY ANALYSIS REQUEST\n"
        f"Ticker: {ticker}\n"
        f"Company Name: {company_name} — USE THIS NAME FOR WEB SEARCHES, NOT THE TICKER\n"
        f"Run ID: {run_id}\n\n"
        f"STRUCTURED DATA FROM APIs (sections relevant to your role):\n{sliced}\n\n"
        f"COVERAGE LOG AND WEB SOURCES:\n{data_output}\n\n"
        + (f"ENRICHED USER CONTEXT (incorporate these focus areas):\n{enriched_context_note}\n\n"
           if enriched_context_note else "")
        + f"SECTOR NOTE: If sector/industry is not in the structured data above, "
        f"use search_web to find it — do not leave sector blank.\n\n"
        f"Please produce your assigned sections of the equity research memo."
    )


# ── Equity pipeline ────────────────────────────────────────────────────────────

async def _run_equity_pipeline(topic: str, run_id: str,
                               user_context: str = "",
                               run_stats: RunStats = None) -> str:
    """
    Run the full equity research pipeline and return the assembled report text.

    Sequence:
      1a. Structured data (Python — Finnhub + FMP + AV + Polygon + EDGAR in parallel)
      1b. Context Processor (optional — only if user_context provided; runs FIRST so
          it can pass Data Harvester Guidance to the next step)
      1c. Data Harvester (serial — web search + coverage log; receives enriched context
          note so searches target gaps identified by the Context Processor)
      2.  6 analyst agents in parallel (fundamental-market, fundamental-financials,
          competitive, risk, valuation, earnings-quality)
      3.  Quant Modeler (after all 6 analysts complete)
      4.  Report Compiler (only after quant completes)
      5.  Review loop (fact checker + review agent, up to max_passes)
      6.  Executive Summary (orchestrator)
    """

    # ── Step 1a: Structured data — Python calls APIs directly ─────────────────
    # Replaces ~30 sequential LLM tool calls with parallel Python calls.
    # Top-level 120s timeout ensures the pipeline never stalls here.
    _sd_start = datetime.datetime.utcnow()
    try:
        structured_data, company_name, exch_info = await asyncio.wait_for(
            _gather_structured_data(topic, run_id), timeout=120
        )
        if run_stats is not None:
            run_stats.structured_data_duration_s = (
                datetime.datetime.utcnow() - _sd_start).total_seconds()
            run_stats.structured_data_status = "ok"
    except asyncio.TimeoutError:
        logger.warning("[%s] TIMEOUT: _gather_structured_data exceeded 120s — continuing with placeholder", run_id)
        structured_data = (
            f"# PRE-GATHERED STRUCTURED DATA FOR: {topic.upper()}\n"
            f"[TIMEOUT: Structured data APIs did not respond within 120s. "
            f"All agents should use web_search to source financial data for this run.]\n"
        )
        company_name = topic  # fallback: use ticker
        exch_info = {"exchange": "UNKNOWN-US", "is_canadian": False}
        if run_stats is not None:
            run_stats.structured_data_duration_s = 120.0
            run_stats.structured_data_status = "timeout"

    # ── Compact source summary — shared by Context Processor and Data Harvester ──
    # Both agents need to know what structured data has been gathered, but neither
    # needs the raw JSON values (~500K tokens for large-cap stocks like AAPL).
    # Passing the full structured_data causes 0 output tokens and an error.
    # This compact description is sufficient: it tells agents what's available
    # so they can identify gaps and avoid re-calling APIs that already ran.
    _is_canadian_run = exch_info.get("is_canadian", False)
    if _is_canadian_run:
        _harvester_sources_summary = (
            "Pre-gathered structured data sources (DO NOT re-call any of these APIs):\n"
            f"  • This is a CANADIAN ({exch_info.get('exchange', 'TSX')}-listed) company — "
            "financials are in CAD unless noted.\n"
            "  • Finnhub:       current quote, 2yr weekly OHLCV, financials, key metrics, "
            "earnings history, analyst ratings (.TO/.V symbol — coverage may be partial)\n"
            "  • FMP:           income statement, balance sheet, cash flow, "
            "key metrics, analyst estimates (.TO/.V symbol — coverage may be partial)\n"
            "  • Alpha Vantage: current price, company overview, income statement, EPS\n"
            "  • Polygon:       SKIPPED — does not cover TSX/TSXV listings\n"
            "  • SEDAR+/EDGAR:  recent Canadian regulatory filings — 40-F/20-F/6-K from "
            "SEC EDGAR for cross-listed issuers, or a SEDAR+ search pointer\n"
            "  • Bank of Canada: policy (overnight) rate + CAD/USD, CAD/EUR, CAD/GBP FX rates\n"
            "  • StatCan:       Canadian CPI, unemployment rate, quarterly GDP\n"
            "  • NewsAPI:       recent news from premium financial outlets including "
            "The Globe and Mail, Financial Post, BNN Bloomberg (last 30 days)\n"
            "  • OpenFIGI:      FIGI instrument mapping — security type, exchange, market sector\n"
            "Total: ~20 pre-gathered structured data sources available to all analysts."
        )
    else:
        _harvester_sources_summary = (
            "Pre-gathered structured data sources (DO NOT re-call any of these APIs):\n"
            "  • Finnhub:       current quote, 2yr weekly OHLCV, financials, key metrics, "
            "earnings history, analyst ratings\n"
            "  • FMP:           income statement (5yr), balance sheet (5yr), cash flow (5yr), "
            "key metrics, analyst estimates\n"
            "  • Alpha Vantage: current price, company overview, income statement, EPS\n"
            "  • Polygon:       ticker details (name/sector/SIC), historical OHLCV, recent news\n"
            "  • SEC EDGAR:     recent filings, SBC, revenues, net income, LT debt, "
            "insider transactions\n"
            "  • NewsAPI:       recent news articles from WSJ, FT, Bloomberg, Reuters, Barron's "
            "(last 30 days — premium financial outlets only)\n"
            "  • OpenFIGI:      FIGI instrument mapping — security type, exchange, market sector\n"
            "Total: ~22 pre-gathered structured data sources available to all analysts."
        )

    # ── Step 1b: Context Processor — only runs if user provided context ──────────
    # Runs FIRST (before Data Harvester) so its Data Harvester Guidance section
    # can direct the harvester's searches toward gaps relevant to the user's focus.
    # Uses the compact source summary (not full structured_data) — passing the full
    # raw JSON payload (~500K tokens for large-cap stocks) causes 0 output tokens.
    # The context processor identifies WHAT to research, not the raw values themselves.
    enriched_context_note = ""
    context_stripped = user_context.strip() if user_context else ""
    if run_stats is not None:
        run_stats.user_context = user_context or ""
    if context_stripped and context_stripped.lower() not in ("none", "n/a", ""):
        logger.info("[%s] STEP 1b: Context Processor (enriching user context — runs before Data Harvester)...", run_id)
        enriched_context_note = await _run_agent(
            context_processor,
            (
                f"USER CONTEXT:\n{user_context}\n\n"
                f"Company Name: {company_name} | Ticker: {topic}\n"
                f"Run ID: {run_id}\n\n"
                f"STRUCTURED DATA ALREADY GATHERED (compact summary — full JSON available to analysts):\n"
                f"{_harvester_sources_summary}\n\n"
                f"Identify gaps relevant to the user context. Fetch missing data within "
                f"your tool budget. Return the ENRICHED CONTEXT NOTE including a "
                f"DATA HARVESTER GUIDANCE section with specific searches the Data Harvester "
                f"should prioritize to fill gaps relevant to the user's focus."
            ),
            "context-processor",
            run_id,
            timeout_seconds=_CONTEXT_PROCESSOR_TIMEOUT,
            run_stats=run_stats,
        )
        logger.info("[%s] Context processor complete (%d chars)", run_id, len(enriched_context_note))
        if run_stats is not None:
            run_stats.context_processor_output = enriched_context_note
    else:
        logger.info("[%s] No user context provided — skipping context_processor", run_id)

    # ── Step 1c: Data Harvester LLM — web search + Coverage Log only ─────────
    _update_status(run_id, "Step 1 — Data Harvester: web search & coverage log…", 15)
    logger.info("[%s] STEP 1c: Data Harvester (web search + coverage log — ~5-10 min)...", run_id)
    data_output = await _run_agent(
        data_harvester,
        (
            f"Company Name: {company_name} | Ticker: {topic}\n"
            f"NOTE: For all searches and queries, use '{company_name}' not the ticker '{topic}'.\n\n"
            f"STRUCTURED DATA ALREADY GATHERED (compact summary — full JSON available to analysts):\n"
            f"{_harvester_sources_summary}\n\n"
            + (
                f"ENRICHED CONTEXT NOTE FROM CONTEXT PROCESSOR:\n{enriched_context_note}\n\n"
                f"IMPORTANT: Read the 'Data Harvester Guidance' section above and prioritize "
                f"those searches first before running general coverage searches.\n\n"
                if enriched_context_note else ""
            )
            + f"---\n\n"
            f"Your tasks (web search + Coverage Log only):\n"
            f"1. Use search_academic_core, search_web, search_news, and search_analyst_reports "
            f"to find unstructured sources. Stop each category once the target count is reached:\n"
            f"   - News/media articles: target ≥10 (WSJ, FT, Bloomberg, Reuters, Barron's)\n"
            f"   - Academic/expert sources: target ≥5\n"
            f"   - Competitor primary sources: target ≥5\n"
            f"   Once all three categories reach their targets, STOP searching immediately.\n"
            f"2. Build the Coverage Log listing the ~20 pre-gathered structured sources above "
            f"PLUS all web sources you found.\n"
            f"3. Run the Coverage Validator on the combined source list.\n"
            f"4. Build the Source Discrepancies table (if source counts differ materially across "
            f"databases, note it; otherwise write 'No source discrepancies identified.').\n"
            f"5. Return: Coverage Log, Coverage Validator, Source Discrepancies, Coverage Note.\n\n"
            f"Run ID: {run_id}"
        ),
        "data-harvester",
        run_id,
        timeout_seconds=_DATA_HARVESTER_TIMEOUT,
        run_stats=run_stats,
    )

    # ── Step 2: Six analyst agents in parallel (per-agent data slicing) ────────
    # PIPELINE GATE: asyncio.gather() blocks until ALL 6 agents have responded
    # (or timed out/errored). The report compiler NEVER runs until this gate clears.
    # Each agent receives only the structured-data sections relevant to its role
    # (Phase 2C), reducing input tokens by 40–70% vs passing the full ~100 KB blob.
    _ctx = dict(
        ticker=topic, company_name=company_name, run_id=run_id,
        structured_data=structured_data, data_output=data_output,
        enriched_context_note=enriched_context_note,
    )

    _update_status(run_id, "Step 2 — 8 analyst agents running in parallel…", 30)
    logger.info("[%s] STEP 2: Running 8 analyst agents in parallel (~5-12 min)...", run_id)
    _analyst_results = await asyncio.gather(
        _run_agent(fundamental_analyst_market,    _make_analyst_context("fundamental-market",     **_ctx), "fundamental-market",     run_id, timeout_seconds=_FUNDAMENTAL_MARKET_TIMEOUT,     run_stats=run_stats),
        _run_agent(fundamental_analyst_financials, _make_analyst_context("fundamental-financials", **_ctx), "fundamental-financials", run_id, timeout_seconds=_FUNDAMENTAL_FINANCIALS_TIMEOUT, run_stats=run_stats),
        _run_agent(competitive_analyst,            _make_analyst_context("competitive-analyst",    **_ctx), "competitive-analyst",    run_id, timeout_seconds=_COMPETITIVE_ANALYST_TIMEOUT,    run_stats=run_stats),
        _run_agent(risk_analyst,                   _make_analyst_context("risk-analyst",           **_ctx), "risk-analyst",           run_id, timeout_seconds=_RISK_ANALYST_TIMEOUT,            run_stats=run_stats),
        _run_agent(valuation_analyst,              _make_analyst_context("valuation-analyst",      **_ctx), "valuation-analyst",      run_id, timeout_seconds=_VALUATION_ANALYST_TIMEOUT,       run_stats=run_stats),
        _run_agent(earnings_quality_agent,         _make_analyst_context("earnings-quality",       **_ctx), "earnings-quality",       run_id, timeout_seconds=_EARNINGS_QUALITY_TIMEOUT,        run_stats=run_stats),
        _run_agent(
            earnings_call_analyst,
            (
                f"EARNINGS CALL RESEARCH REQUEST\n"
                f"Ticker: {topic}\n"
                f"Company: {company_name}\n"
                f"Run ID: {run_id}\n\n"
                f"Search for and extract highlights from the most recent earnings call "
                f"transcript for {company_name} ({topic})."
            ),
            "earnings-call",
            run_id,
            timeout_seconds=_EARNINGS_CALL_TIMEOUT,
            run_stats=run_stats,
        ),
        _run_agent(
            industry_research_agent,
            (
                f"INDUSTRY RESEARCH REQUEST\n"
                f"Ticker: {topic}\n"
                f"Company: {company_name}\n"
                f"Run ID: {run_id}\n\n"
                f"Produce the Industry Research section for {company_name} ({topic}). "
                f"Focus on the industry-level landscape: cycle stage, structural forces, "
                f"regulatory environment, innovation trends, macro sensitivities, and "
                f"relevance to the target company. Do not cover company-specific financials."
            ),
            "industry-research",
            run_id,
            timeout_seconds=_INDUSTRY_RESEARCH_TIMEOUT,
            run_stats=run_stats,
        ),
        return_exceptions=True,
    )
    logger.info("[%s] STEP 2: All 8 analysts complete — proceeding to quant modeler", run_id)

    # Convert any exception results to placeholder strings (defense-in-depth)
    _analyst_labels = ["fundamental-market", "fundamental-financials", "competitive-analyst",
                       "risk-analyst", "valuation-analyst", "earnings-quality",
                       "earnings-call", "industry-research"]
    _processed = []
    for _lbl, _res in zip(_analyst_labels, _analyst_results):
        if isinstance(_res, Exception):
            logger.error("[%s] %s raised %s: %s", run_id, _lbl, type(_res).__name__, _res)
            _processed.append(f"[ERROR: {_lbl} failed: {_res}]")
        else:
            _processed.append(_res)
    # ── Retry failed analysts (up to _MAX_ANALYST_RETRIES rounds) ────────────
    _MAX_ANALYST_RETRIES = CONFIG.get("retry", {}).get("max_analyst_retries", 3)
    if _MAX_ANALYST_RETRIES > 0:
        _agent_retry_map = {
            0: (fundamental_analyst_market,    _FUNDAMENTAL_MARKET_TIMEOUT),
            1: (fundamental_analyst_financials, _FUNDAMENTAL_FINANCIALS_TIMEOUT),
            2: (competitive_analyst,           _COMPETITIVE_ANALYST_TIMEOUT),
            3: (risk_analyst,                  _RISK_ANALYST_TIMEOUT),
            4: (valuation_analyst,             _VALUATION_ANALYST_TIMEOUT),
            5: (earnings_quality_agent,        _EARNINGS_QUALITY_TIMEOUT),
            6: (earnings_call_analyst,         _EARNINGS_CALL_TIMEOUT),
            7: (industry_research_agent,       _INDUSTRY_RESEARCH_TIMEOUT),
        }
        for _retry_round in range(1, _MAX_ANALYST_RETRIES + 1):
            _failed_indices = [i for i, out in enumerate(_processed) if _is_placeholder(out)]
            if not _failed_indices:
                break
            logger.info(
                "[%s] ANALYST RETRY round %d/%d: %d failed — retrying: %s",
                run_id, _retry_round, _MAX_ANALYST_RETRIES,
                len(_failed_indices),
                [_analyst_labels[i] for i in _failed_indices],
            )
            _retry_tasks = []
            for i in _failed_indices:
                _agent, _timeout = _agent_retry_map[i]
                _retry_tasks.append(
                    _run_agent(
                        _agent,
                        _make_analyst_context(_analyst_labels[i], **_ctx),
                        f"{_analyst_labels[i]}-retry-{_retry_round}",
                        run_id,
                        timeout_seconds=_timeout,
                        run_stats=run_stats,
                    )
                )
            _retry_results = await asyncio.gather(*_retry_tasks, return_exceptions=True)
            for j, i in enumerate(_failed_indices):
                _rr = _retry_results[j]
                _rlbl = _analyst_labels[i]
                if isinstance(_rr, Exception):
                    logger.error("[%s] %s retry-%d failed: %s", run_id, _rlbl, _retry_round, _rr)
                elif not _is_placeholder(_rr):
                    logger.info("[%s] %s retry-%d succeeded (%d chars)", run_id, _rlbl, _retry_round, len(_rr))
                    _processed[i] = _rr
                else:
                    logger.warning("[%s] %s retry-%d still placeholder", run_id, _rlbl, _retry_round)

    (fundamental_market_out, fundamental_financials_out,
     competitive_out, risk_out, valuation_out, earnings_out,
     earnings_call_out, industry_research_out) = _processed

    # Quality gate: flag runs where too many analysts returned placeholder output
    _placeholder_count = count_analyst_placeholders(_processed)
    if run_stats is not None:
        run_stats.analyst_placeholder_count = _placeholder_count
    _quality_warning = ""
    if _placeholder_count > 3:
        _quality_warning = (
            f"\n\n> ⚠️ **QUALITY WARNING**: {_placeholder_count}/8 analyst agents returned "
            f"placeholder outputs (timeout/rate-limit/error). This report is significantly "
            f"incomplete. Check the debug report for details.\n\n"
        )
        logger.warning("[%s] %d/8 analysts returned placeholders", run_id, _placeholder_count)

    # ── Step 3: Quant Modeler ──────────────────────────────────────────────────
    # IMPORTANT: Do NOT pass the full structured_data here.
    # For large-cap stocks the full payload (20+ raw API JSON blobs, financial
    # statements, SEC filings, news articles) can exceed 500K input tokens,
    # which causes the model to return 0 output tokens and error.
    # The quant agent only needs price/volume/metrics data — extract those sections.
    _update_status(run_id, "Step 3 — Quant Modeler: indicators, charts & options data…", 65)
    logger.info("[%s] STEP 3: Quant Modeler (technical indicators, beta, VaR, risk metrics)...", run_id)

    # Sections the quant modeler actually needs (price, OHLCV, metrics, earnings)
    # Everything else (income statements, balance sheets, SEC filings, news, FIGI)
    # is not used for technical / statistical analysis and bloats the context.
    _QUANT_SECTIONS = {
        "price_finnhub",
        "historical_prices_2y_weekly_finnhub",
        "key_metrics_finnhub",
        "earnings_finnhub",
        "analyst_ratings_finnhub",
        "historical_ohlcv_polygon",
        "ticker_details_polygon",
        "key_metrics_fmp",
    }

    def _extract_structured_sections(text: str, keep: set) -> str:
        """
        Extract only the named ## sections from a structured data block.
        Preserves the header lines (everything before the first ## section).
        """
        parts = re.split(r'\n(?=## )', text)
        header_parts = [p for p in parts if not p.startswith("## ")]
        kept_parts   = [
            p for p in parts
            if p.startswith("## ") and any(
                p.startswith(f"## {name}") for name in keep
            )
        ]
        result = "\n".join(header_parts + kept_parts)
        original_len = len(text)
        kept_len     = len(result)
        logger.info(
            "[%s] quant structured data: %d → %d chars (%.0f%% of full payload)",
            run_id, original_len, kept_len,
            100.0 * kept_len / original_len if original_len else 0,
        )
        return result

    quant_structured_data = _extract_structured_sections(structured_data, _QUANT_SECTIONS)

    quant_context = (
        f"EQUITY QUANT ANALYSIS REQUEST\n"
        f"Ticker / Company: {topic} ({company_name})\n"
        f"Run ID: {run_id}\n\n"
        f"PRICE & METRICS DATA FROM APIs:\n{quant_structured_data}\n\n"
        f"FUNDAMENTAL ANALYSIS (THESIS & MARKET):\n{fundamental_market_out}\n\n"
        f"FUNDAMENTAL ANALYSIS (FINANCIALS):\n{fundamental_financials_out}\n\n"
        f"VALUATION & SCENARIOS ANALYSIS:\n{valuation_out}\n\n"
        f"Produce the Quant Dashboard (technical indicators, statistical models, risk metrics)."
    )
    quant_out = await _run_agent(quant_modeler_equity, quant_context, "quant-equity",
                                  run_id, timeout_seconds=_QUANT_EQUITY_TIMEOUT,
                                  run_stats=run_stats)

    # ── Step 4: Report Compiler ────────────────────────────────────────────────
    # PIPELINE GATE: only reached after all 6 analysts AND quant modeler have completed.
    # Sanitise any error/timeout placeholders before passing to the compiler.
    # Raw placeholders cause the compiler to return 0 output tokens (model refusal).
    _update_status(run_id, "Step 4 — Compiling professional research report…", 75)
    logger.info("[%s] STEP 4: Report Compiler (assembling 8-section research report)...", run_id)
    _exchange_label = exch_info.get("exchange", "UNKNOWN")
    _currency_note = (
        "LISTING: Canadian (TSX/TSXV). All financial figures in CAD (C$); state the "
        "USD/CAD rate used where sources were in USD; note FX exposure explicitly "
        "in the Financial Analysis section.\n"
        if exch_info.get("is_canadian") else
        "LISTING: US. Financial figures in USD.\n"
    )
    compile_context = (
        f"REPORT COMPILATION REQUEST\n"
        f"Ticker / Company: {topic} ({company_name})\n"
        f"Exchange: {_exchange_label}\n"
        f"Report Date: {datetime.date.today().isoformat()}\n"
        f"{_currency_note}"
        f"Run ID: {run_id}\n\n"
        + _quality_warning
        + f"Assemble the following analyst outputs into the professional 8-section equity "
        f"research report defined in your instructions (cover page, Executive Summary, "
        f"Company Overview, Industry and Competitive Position, Financial Analysis, "
        f"Earnings Quality and Risk Factors, Valuation, Quantitative Analysis, Appendix). "
        f"Do not add new analysis — compile only.\n\n"
        f"--- FUNDAMENTAL ANALYSIS (SECTIONS 1-2: THESIS & MARKET) ---\n"
        f"{_clean_for_compiler('Fundamental Market', fundamental_market_out)}\n\n"
        f"--- FUNDAMENTAL ANALYSIS (SECTIONS 9,11,12,13: FINANCIALS) ---\n"
        f"{_clean_for_compiler('Fundamental Financials', fundamental_financials_out)}\n\n"
        f"--- COMPETITIVE & STRATEGIC ANALYSIS ---\n"
        f"{_clean_for_compiler('Competitive Analyst', competitive_out)}\n\n"
        f"--- RISK & QUALITY ANALYSIS ---\n"
        f"{_clean_for_compiler('Risk Analyst', risk_out)}\n\n"
        f"--- VALUATION & SCENARIOS ANALYSIS ---\n"
        f"{_clean_for_compiler('Valuation Analyst', valuation_out)}\n\n"
        f"--- EARNINGS QUALITY & ALPHA SIGNALS ---\n"
        f"{_clean_for_compiler('Earnings Quality', earnings_out)}\n\n"
        f"--- EARNINGS CALL HIGHLIGHTS ---\n"
        f"{_clean_for_compiler('Earnings Call Analyst', earnings_call_out)}\n\n"
        f"--- INDUSTRY RESEARCH ---\n"
        f"{_clean_for_compiler('Industry Research Agent', industry_research_out)}\n\n"
        f"--- QUANT DASHBOARD ---\n"
        f"{_clean_for_compiler('Quant Modeler', quant_out)}\n"
    )
    compiled = await _run_agent(report_compiler, compile_context, "report-compiler",
                                 run_id, run_stats=run_stats)

    # ── Step 5: Review loop ────────────────────────────────────────────────────
    review_notes_text = ""
    try:
        # Guard: skip the review loop if the compiled report is empty or a placeholder.
        # An empty/placeholder compiled report means the report-compiler itself failed;
        # running the fact-checker and review-agent against it only produces "content
        # is missing" apologies that get fed back to a compiler that still has nothing
        # to work with — wasting 3 passes and producing the wrong exec-summary output.
        if _is_placeholder(compiled):
            logger.warning("[%s] compiled report is empty/placeholder — skipping review loop", run_id)
            review_notes_text = (
                f"\n\n---\n\n## Review Notes\n\n"
                f"*The review loop was skipped because the compiled report was empty or "
                f"contained only placeholder content (the report-compiler agent did not "
                f"return usable output). Check the debug report for which agents failed.*\n"
            )
        else:
            for pass_num in range(1, _MAX_REVIEW_PASSES + 1):
                logger.info("[%s] STEP 5: Review pass %d/%d — fact-checker + review-agent running in parallel...",
                            run_id, pass_num, _MAX_REVIEW_PASSES)
                # Phase 2E: run fact checker and review agent in parallel — they are independent
                _review_msg = f"Review the following equity research report for {topic} ({company_name}):\n\n{compiled}"
                fact_result, review_result = await asyncio.gather(
                    _run_agent(fact_checker,  _review_msg, f"fact-checker-pass-{pass_num}",  run_id, run_stats=run_stats),
                    _run_agent(review_agent,  _review_msg, f"review-agent-pass-{pass_num}",  run_id, run_stats=run_stats),
                )

                fact_passed = "PASS" in fact_result.upper()
                review_passed = "PASS" in review_result.upper()

                if fact_passed and review_passed:
                    logger.info("[%s] STEP 5: Review pass %d/%d PASSED ✓ — proceeding to executive summary",
                                run_id, pass_num, _MAX_REVIEW_PASSES)
                    break
                logger.info("[%s] STEP 5: Review pass %d/%d verdict — fact-checker: %s | review-agent: %s — re-compiling...",
                            run_id, pass_num, _MAX_REVIEW_PASSES,
                            "PASS" if fact_passed else "FAIL",
                            "PASS" if review_passed else "FAIL")

                if pass_num < _MAX_REVIEW_PASSES:
                    # Re-compile with feedback so the next pass reviews the improved version.
                    # Only append original analyst outputs when the compiled report is
                    # empty/placeholder — if it is already a full report (> 1 000 chars),
                    # adding ~120 K of analyst text doubles the context size and can push
                    # the model past its effective output range, causing it to return a
                    # tiny stub (< 200 chars) that silently replaces the good compiled report.
                    if _is_placeholder(compiled) or len(compiled) < 1_000:
                        analyst_rebuild = (
                            f"--- ORIGINAL ANALYST OUTPUTS (use to rebuild missing sections) ---\n"
                            f"--- FUNDAMENTAL ANALYSIS (SECTIONS 1-2: THESIS & MARKET) ---\n{fundamental_market_out}\n\n"
                            f"--- FUNDAMENTAL ANALYSIS (SECTIONS 9,10,11,12,13: FINANCIALS) ---\n{fundamental_financials_out}\n\n"
                            f"--- COMPETITIVE & STRATEGIC ANALYSIS ---\n{competitive_out}\n\n"
                            f"--- RISK & QUALITY ANALYSIS ---\n{risk_out}\n\n"
                            f"--- VALUATION & SCENARIOS ANALYSIS ---\n{valuation_out}\n\n"
                            f"--- EARNINGS QUALITY & ALPHA SIGNALS ---\n{earnings_out}\n\n"
                            f"--- QUANT DASHBOARD ---\n{quant_out}\n"
                        )
                        logger.info("[%s] Pass %d: compiled is placeholder — including original analyst outputs for rebuild", run_id, pass_num)
                    else:
                        analyst_rebuild = ""
                        logger.info("[%s] Pass %d: compiled is %d chars — omitting analyst outputs from revise context", run_id, pass_num, len(compiled))
                    revise_context = (
                        f"REVISION REQUEST — Pass {pass_num}\n"
                        f"Ticker / Company: {topic} ({company_name})\n\n"
                        f"The following issues were found in the compiled report. "
                        f"Revise and reassemble the full report addressing all issues.\n\n"
                        f"FACT CHECKER FEEDBACK:\n{fact_result}\n\n"
                        f"REVIEW AGENT FEEDBACK:\n{review_result}\n\n"
                        f"COMPILED REPORT:\n{compiled}\n\n"
                        f"{analyst_rebuild}"
                    )
                    new_compiled = await _run_agent(
                        report_compiler, revise_context, f"report-compiler-pass-{pass_num}",
                        run_id, run_stats=run_stats,
                    )
                    # Guard: if the revised output is tiny (model hit context/output limits
                    # or returned a "no changes needed" stub), keep the previous compiled
                    # report rather than replacing it with a stub and breaking the pipeline.
                    if _is_placeholder(new_compiled) or len(new_compiled) < 1_000:
                        logger.warning(
                            "[%s] Pass %d: compiler returned tiny output (%d chars) — keeping previous (%d chars) and exiting loop",
                            run_id, pass_num, len(new_compiled), len(compiled),
                        )
                        break
                    compiled = new_compiled
                else:
                    # Max passes reached — append Review Notes to final report
                    logger.info("[%s] Max review passes reached — appending Review Notes", run_id)
                    review_notes_text = (
                        f"\n\n---\n\n## Review Notes\n\n"
                        f"*This report reached the maximum number of review passes ({_MAX_REVIEW_PASSES}). "
                        f"The following issues were flagged but not fully resolved:*\n\n"
                        f"**Fact Checker (Pass {pass_num}):**\n{fact_result}\n\n"
                        f"**Review Agent (Pass {pass_num}):**\n{review_result}\n"
                    )
    except Exception as review_err:
        logger.error("[%s] Review loop error: %s — using unreviewed report", run_id, review_err)
        review_notes_text = (
            f"\n\n---\n\n## Review Notes\n\n"
            f"*The review loop encountered an error and could not complete: {review_err}. "
            f"This report has not been fully fact-checked or reviewed.*\n"
        )

    # ── Step 6: Executive Summary (orchestrator writes it last, up to 3 attempts) ─
    # Pass a compact extract rather than the full compiled report (~50K tokens).
    # The orchestrator only needs: rating/fair-value/E[TR]/buy-trim bands/quality
    # score/entry posture/decision gates/catalysts (all in valuation_out) plus the
    # core thesis narrative and top risks. This cuts Pro input tokens by ~75–80%.
    _update_status(run_id, "Step 5 — Review & quality check…", 88)
    logger.info("[%s] STEP 6: Executive Summary (orchestrator)...", run_id)
    _thesis_excerpt = (
        fundamental_market_out[:2000].rsplit('\n', 1)[0]
        if len(fundamental_market_out) > 2000 else fundamental_market_out
    )
    _risk_excerpt = (
        risk_out[:1500].rsplit('\n', 1)[0]
        if len(risk_out) > 1500 else risk_out
    )
    exec_context = (
        f"EXECUTIVE SUMMARY REQUEST\n"
        f"Ticker / Company: {topic} ({company_name})\n\n"
        f"Write only the Executive Summary section using the analyst outputs below. "
        f"All required fields — rating, fair value, E[TR], buy/trim bands, quality "
        f"score, entry posture, decision gates, and dated catalysts — are in the "
        f"Valuation output. Use the thesis and risk excerpts for narrative context.\n\n"
        f"--- VALUATION, SCENARIOS & DECISION GATES ---\n{valuation_out}\n\n"
        f"--- INVESTMENT THESIS (excerpt) ---\n{_thesis_excerpt}\n\n"
        f"--- KEY RISKS (excerpt) ---\n{_risk_excerpt}\n"
    )
    _MAX_EXEC_RETRIES = CONFIG.get("retry", {}).get("max_exec_summary_retries", 3)
    exec_summary = ""
    for _exec_attempt in range(1, _MAX_EXEC_RETRIES + 1):
        _exec_label = "exec-summary" if _exec_attempt == 1 else f"exec-summary-attempt-{_exec_attempt}"
        exec_summary = await _run_agent(
            research_orchestrator, exec_context, _exec_label, run_id, run_stats=run_stats
        )
        if not _is_placeholder(exec_summary):
            if _exec_attempt > 1:
                logger.info("[%s] exec-summary succeeded on attempt %d", run_id, _exec_attempt)
            break
        logger.warning(
            "[%s] exec-summary attempt %d/%d failed — %s",
            run_id, _exec_attempt, _MAX_EXEC_RETRIES,
            "retrying" if _exec_attempt < _MAX_EXEC_RETRIES else "giving up",
        )
    if _is_placeholder(exec_summary):
        logger.error("[%s] exec-summary failed after %d attempts — sending report without executive summary",
                     run_id, _MAX_EXEC_RETRIES)
        exec_summary = (
            "## Executive Summary\n\n"
            "*Executive summary unavailable — the orchestrator could not produce a summary "
            f"after {_MAX_EXEC_RETRIES} attempts. Refer to individual sections below.*\n"
        )

    # ── Assemble final report ──────────────────────────────────────────────────
    # The compiler produces the cover page followed by "## 1. Executive Summary"
    # (its own compiled version). The orchestrator's canonical summary (written
    # above, AFTER compile) replaces that section IN PLACE so the cover page
    # stays first. If the compiler emitted no Executive Summary section, fall
    # back to prepending the orchestrator summary (legacy behavior).
    _exec_section_pat = re.compile(
        r'\n#{2,3}[ \t]+(?:\d+\.[ \t]*)?Executive Summary\b.*?(?=\n##[ \t]|\Z)',
        flags=re.DOTALL | re.IGNORECASE,
    )
    # Strip the orchestrator's own "## Executive Summary" header so the numbered
    # section header is kept exactly once.
    _exec_body = re.sub(
        r'^\s*#{2,3}[ \t]+(?:\d+\.[ \t]*)?Executive Summary[^\n]*\n', '',
        exec_summary, count=1, flags=re.IGNORECASE,
    ).strip()
    if _exec_section_pat.search(compiled):
        # lambda repl: exec summary text may contain backslashes — must not be
        # interpreted as regex group references by re.sub.
        compiled = _exec_section_pat.sub(
            lambda m: f"\n## 1. Executive Summary\n\n{_exec_body}\n",
            compiled, count=1,
        )
        final_body = compiled
    else:
        final_body = f"{exec_summary}\n\n---\n\n{compiled}"

    # Formatting rule (professional report format): no em dashes anywhere in the
    # document. The compiler/orchestrator prompts enforce this; this deterministic
    # backstop catches anything that slips through, including analyst text pasted
    # verbatim. En dashes (numeric ranges) are left untouched.
    final_body = final_body.replace(" — ", ": ").replace("—", "-")

    cost_section = format_cost_summary(run_stats) if run_stats is not None else ""
    cost_section = cost_section.replace(" — ", ": ").replace("—", "-")
    return final_body, review_notes_text, cost_section


def _parse_mode_detector_output(raw: str) -> tuple[str, str]:
    """
    Parse the mode detector's output into (report_mode, mode_rationale).

    Expected format from the agent:
        REPORT_MODE: research
        RATIONALE: Topic is a structural exploration...

    Falls back to "research" if parsing fails.
    """
    report_mode = "research"
    mode_rationale = "Auto-detected as research mode (default fallback)."
    for line in raw.splitlines():
        line = line.strip()
        if line.upper().startswith("REPORT_MODE:"):
            val = line.split(":", 1)[1].strip().lower()
            if val in ("research", "both", "signal"):
                report_mode = val
        elif line.upper().startswith("RATIONALE:"):
            mode_rationale = line.split(":", 1)[1].strip()
    return report_mode, mode_rationale


def _parse_signal_agent_output(raw: str) -> dict:
    """
    Parse Signal Agent output into a structured dict.

    Returns:
        {
            "tier": int (1, 2, or 3),
            "tier_rationale": str,
            "recommendation": str,
            "full_text": str,
        }
    Falls back to tier=3 on parse failure.
    """
    result = {
        "tier": 3,
        "tier_rationale": "Unable to parse signal agent output — defaulting to observational.",
        "recommendation": raw,
        "full_text": raw,
    }
    lines = raw.splitlines()
    in_recommendation = False
    recommendation_lines = []

    for line in lines:
        stripped = line.strip()
        if stripped.lower().startswith("conviction tier:"):
            try:
                tier_str = stripped.split(":", 1)[1].strip()
                tier_val = int(tier_str[0])  # take first character as digit
                if tier_val in (1, 2, 3):
                    result["tier"] = tier_val
            except (ValueError, IndexError):
                pass
        elif stripped.lower().startswith("tier rationale:"):
            result["tier_rationale"] = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("### Recommendation"):
            in_recommendation = True
        elif in_recommendation:
            recommendation_lines.append(line)

    if recommendation_lines:
        result["recommendation"] = "\n".join(recommendation_lines).strip()

    return result


def _get_section5_mode(report_mode: str, signal_tier: int) -> str:
    """
    Determine the Section 5 rendering mode for the Report Compiler.
    Returns a string label the compiler uses to select the rendering rule.
    """
    if report_mode == "research" or signal_tier == 3:
        return "market_relevance"
    elif signal_tier == 1:
        return "trade_recommendation"
    elif signal_tier == 2:
        return "investment_implications"
    return "market_relevance"  # safe default


async def _run_deep_research_agent(
    topic: str,
    source_package: str,
    data_manifest: str,
    report_mode: str,
    run_id: str,
    identifier: str,
    run_stats: "RunStats" = None,
) -> str:
    """
    Run the Gemini Deep Research agent and save the Thematic Synthesis Document to GCS.

    Returns the synthesis document text (full_text from parse result).
    On failure/timeout, logs the error and returns the source_package as fallback
    so the Macro Analyst can still run in degraded mode.
    """
    logger.info("[%s] Phase 1e: Gemini Deep Research (expanding sources, thematic synthesis)...", run_id)

    if run_stats is not None:
        record_agent_start(run_stats, "deep-research")

    raw_output = ""
    status = "success"

    try:
        api_key = _get_google_ai_api_key()
        if not api_key:
            logger.warning("[%s] Phase 1e: No google-ai-api-key available — falling back to Source Validator output", run_id)
            status = "error"
            raw_output = source_package  # fallback
            if run_stats is not None:
                record_agent_complete(
                    run_stats,
                    "deep-research",
                    "[ERROR: No google-ai-api-key available — Deep Research skipped.]",
                    model="gemini-deep-research",
                    input_tokens=0,
                    output_tokens=0,
                    search_calls=0,
                )
            return raw_output

        raw_output = await run_deep_research(
            topic=topic,
            source_package=source_package,
            data_manifest=data_manifest,
            report_mode=report_mode,
            api_key=api_key,
            timeout=_DEEP_RESEARCH_TIMEOUT,
        )
        parsed = parse_synthesis_document(raw_output)
        if not parsed["has_all_sections"]:
            logger.warning(
                "[%s] Deep Research output missing sections: %s — first 800 chars: %r",
                run_id, parsed["missing_sections"], raw_output[:800]
            )
        logger.info(
            "[%s] Phase 1e: Deep Research complete — %d chars, %d additional sources",
            run_id, len(raw_output), parsed["sources_added_count"]
        )

        # Save synthesis document to GCS immediately (before Macro Analyst runs)
        synthesis_save = save_report(
            content=raw_output,
            report_type="macro",
            identifier=identifier,
            file_suffix="synthesis",
        )
        if synthesis_save.get("saved"):
            logger.info("[%s] Synthesis document saved to %s", run_id, synthesis_save.get("gcs_uri"))
        else:
            logger.warning("[%s] Synthesis document save failed (non-fatal): %s",
                           run_id, synthesis_save.get("error"))

    except TimeoutError as e:
        logger.warning("[%s] Phase 1e: Deep Research TIMEOUT — %s — falling back to Source Validator output", run_id, e)
        status = "timeout"
        raw_output = source_package  # fallback
    except Exception as e:
        logger.error("[%s] Phase 1e: Deep Research ERROR — %s — falling back to Source Validator output", run_id, e)
        status = "error"
        raw_output = source_package  # fallback

    if run_stats is not None:
        # _detect_status() infers status from the result string prefix — pass a
        # properly prefixed placeholder for error/timeout so the debug report
        # classifies them correctly. For success, pass the actual synthesis text.
        if status == "timeout":
            _dr_stats_result = "[AGENT TIMEOUT: Deep Research timed out — pipeline used fallback output.]"
        elif status == "error":
            _dr_stats_result = "[ERROR: Deep Research failed — pipeline used fallback output.]"
        else:
            _dr_stats_result = raw_output  # success: actual synthesis text
        record_agent_complete(
            run_stats,
            "deep-research",
            _dr_stats_result,
            model="gemini-deep-research",
            input_tokens=0,
            output_tokens=0,
            search_calls=0,
            # Cost is per-query, not per-token — tracked separately via config.yaml
        )
        _dr_cost = CONFIG.get("pricing", {}).get("deep_research_cost_per_query", 0.0)
        if _dr_cost and status == "success":
            run_stats.total_cost_usd = round(run_stats.total_cost_usd + _dr_cost, 6)

    return raw_output


# ── Macro pipeline ─────────────────────────────────────────────────────────────

async def _run_macro_pipeline(topic: str, run_id: str,
                              user_context: str = "",
                              run_stats: "RunStats" = None,
                              trade_signal: bool | None = None,
                              deep_dive: bool = False) -> str:
    """
    Run the full macro/thematic research pipeline and return the assembled report text.

    Sequence:
      0.  Mode Detection (classify request before data gathering)
      1a. Core FRED data (Python direct)
      1b. Context Processor (optional — runs FIRST so Data Harvester Guidance
          can direct the Macro Data Agent's searches toward the user's focus)
      1c. Macro Data Agent (LLM — receives enriched context note; topic-specific
          data + web search guided by user focus)
      1d. Macro Source Validator (validates source-topic alignment; fills gaps)
      2.  Macro Analyst (8-section report including Literature Review)
      3.  Quant Modeler (Macro) (geography-aware econometric models)
      4.  Macro Report Compiler (assembles 8 sections + appendices)
      5.  Review loop (fact checker + review agent, up to max_passes)
    """

    # ── Phase 0: Mode Detection ────────────────────────────────────────────────
    # Classify the request before any data gathering. Explicit flags override
    # the LLM classifier. "signal"-only mode is reserved for future use.
    if deep_dive:
        report_mode = "research"
        mode_rationale = "deep_dive=True — signal mode suppressed by caller."
        logger.info("[%s] Phase 0: Mode forced to 'research' (deep_dive=True)", run_id)
    elif trade_signal is True:
        report_mode = "both"
        mode_rationale = "trade_signal=True — signal mode activated by caller."
        logger.info("[%s] Phase 0: Mode forced to 'both' (trade_signal=True)", run_id)
    elif trade_signal is False:
        report_mode = "research"
        mode_rationale = "trade_signal=False — signal mode suppressed by caller."
        logger.info("[%s] Phase 0: Mode forced to 'research' (trade_signal=False)", run_id)
    else:
        # Auto-detect via LLM classifier
        logger.info("[%s] Phase 0: Auto-detecting report mode via classifier...", run_id)
        _mode_raw = await _run_agent(
            macro_mode_detector,
            f"Macro research topic: {topic}",
            "mode-detector",
            run_id,
            timeout_seconds=_MODE_DETECTOR_TIMEOUT,
            run_stats=run_stats,
        )
        report_mode, mode_rationale = _parse_mode_detector_output(_mode_raw)
        logger.info("[%s] Phase 0: Detected report_mode='%s' — %s", run_id, report_mode, mode_rationale)

    # Store mode metadata on run_stats for use in meta block
    if run_stats is not None:
        run_stats.report_mode = report_mode          # dynamic attribute
        run_stats.mode_rationale = mode_rationale    # dynamic attribute

    # ── Step 1a: Core macro data — Python fetches directly ──────────────────
    # 90s top-level timeout: covers FRED + World Bank + OECD + IMF + ECB + AV + Polygon.
    logger.info("[%s] STEP 1a: Fetching macro data (FRED + WB + OECD + IMF + ECB + AV + Polygon)...", run_id)
    _macro_gather_start = datetime.datetime.utcnow()
    try:
        macro_data_dict = await asyncio.wait_for(
            _gather_macro_data(run_id, topic=topic), timeout=90
        )
        if run_stats is not None:
            run_stats.structured_data_duration_s = (
                datetime.datetime.utcnow() - _macro_gather_start
            ).total_seconds()
            run_stats.structured_data_status = "ok"
    except asyncio.TimeoutError:
        logger.warning("[%s] TIMEOUT: _gather_macro_data exceeded 90s — continuing with placeholder", run_id)
        if run_stats is not None:
            run_stats.structured_data_duration_s = 90.0
            run_stats.structured_data_status = "timeout"
        macro_data_dict = {
            "_timeout": (
                "## _timeout\n[TIMEOUT: Background macro data APIs did not respond within 90s. "
                "Use web_search to source macro data for this run.]\n"
            ),
        }
    logger.info("[%s] STEP 1a: Macro data complete (%d sources)", run_id, len(macro_data_dict))

    # ── Step 1b: Context Processor — enrich user context (optional) ──────────
    # Runs FIRST so the Data Harvester Guidance section can direct the Macro Data
    # Agent's searches toward gaps relevant to the user's focus.
    enriched_context_note = ""
    if run_stats is not None:
        run_stats.user_context = user_context or ""
    if user_context and user_context.strip().lower() not in ("", "none", "n/a"):
        logger.info("[%s] STEP 1b: Context Processor (enriching user context — runs before Macro Data Agent)...", run_id)
        enriched_context_note = await _run_agent(
            context_processor,
            (
                f"USER CONTEXT:\n{user_context}\n\n"
                f"PRE-GATHERED MACRO DATA INVENTORY:\n{_macro_data_manifest(macro_data_dict)}\n\n"
                f"Topic: {topic}\nRun ID: {run_id}\n\n"
                f"Identify gaps in the data relative to the user's focus. "
                f"Fetch missing data within your budget. Return the ENRICHED CONTEXT NOTE "
                f"including a DATA HARVESTER GUIDANCE section with specific searches the "
                f"Macro Data Agent should prioritize to fill gaps relevant to the user's focus."
            ),
            "context-processor",
            run_id,
            timeout_seconds=_CONTEXT_PROCESSOR_TIMEOUT,
            run_stats=run_stats,
        )
        logger.info("[%s] Context processor complete (%d chars)", run_id, len(enriched_context_note))
        if run_stats is not None:
            run_stats.context_processor_output = enriched_context_note
    else:
        logger.info("[%s] STEP 1b: No user context — skipping context processor", run_id)

    # ── Step 1c: Macro Data Agent LLM — topic-specific data + web search ────
    logger.info("[%s] STEP 1c: Macro Data Agent (web search, topic-specific data + sources — ~5-10 min)...", run_id)
    data_output = await _run_agent(
        macro_data_agent,
        (
            f"PRE-GATHERED MACRO DATA (background context — DO NOT re-fetch):\n\n"
            f"{_slice_macro_data(macro_data_dict, 'macro-data-agent')}\n\n"
            f"---\n\n"
            f"Macro research topic: {topic}\n\n"
            + (
                f"ENRICHED CONTEXT NOTE FROM CONTEXT PROCESSOR:\n{enriched_context_note}\n\n"
                f"IMPORTANT: Read the 'Data Harvester Guidance' section above and prioritize "
                f"those searches first before running general coverage searches.\n\n"
                if enriched_context_note else ""
            )
            + f"IMPORTANT: Focus all data gathering on the topic's primary geography and theme. "
            f"Do NOT expand on the US data above unless it is a direct driver of this topic. "
            f"For non-US topics (e.g., European, German, UK, EM), source data from the relevant "
            f"national/regional statistics agencies, central banks, and research institutions "
            f"(Eurostat, ECB, Bundesbank, ONS, IMF, OECD, BIS) via web search — not FRED.\n\n"
            f"Your tasks:\n"
            f"1. If the topic is US-focused: fetch relevant FRED series not already in the data above.\n"
            f"   If the topic is non-US: use web_search to find the equivalent local data (GDP, CPI, "
            f"   policy rate, employment, PMI) from authoritative sources for the correct geography.\n"
            f"2. Use web_search/search_news to find sources. Stop each category when target is reached:\n"
            f"   - Recent news articles: target ≥5 (FT, WSJ, Bloomberg, Reuters, The Economist)\n"
            f"   - Relevant central bank documents (ECB, BoE, Fed, BoJ — match the topic's geography): target ≥2\n"
            f"   - Academic/research institution papers: target ≥2\n"
            f"   Once all categories reach their targets, STOP searching.\n"
            f"3. Return: Data Package (topic-relevant data table), Source Log, Coverage Summary.\n\n"
            f"Run ID: {run_id}"
        ),
        "macro-data-agent",
        run_id,
        timeout_seconds=_MACRO_DATA_AGENT_TIMEOUT,
        run_stats=run_stats,
    )

    # ── Step 1d: Macro Source Validator — validate + augment source package ──
    logger.info("[%s] STEP 1d: Macro Source Validator (validating + augmenting source package)...", run_id)
    source_validator_out = await _run_agent(
        macro_source_validator,
        (
            f"Macro research topic: {topic}\n\n"
            f"MACRO DATA AGENT OUTPUT (sources to validate):\n{data_output}\n\n"
            f"Validate whether the gathered sources match the topic's primary geography and theme. "
            f"Issue targeted additional searches for any significant gaps in academic coverage, "
            f"historical analog papers, or central bank publications. "
            f"Return the Augmented Source Package and Validation Summary.\n\n"
            f"Run ID: {run_id}"
        ),
        "macro-source-validator",
        run_id,
        timeout_seconds=_MACRO_SOURCE_VALIDATOR_TIMEOUT,
        run_stats=run_stats,
    )

    # ── Phase 1e: Gemini Deep Research — thematic synthesis + source expansion ──
    _identifier = topic.replace(" ", "-").replace("/", "-").lower()
    synthesis_doc = await _run_deep_research_agent(
        topic=topic,
        source_package=source_validator_out,
        data_manifest=_macro_data_manifest(macro_data_dict),
        report_mode=report_mode,
        run_id=run_id,
        identifier=_identifier,
        run_stats=run_stats,
    )
    logger.info("[%s] Phase 1e: Synthesis document ready (%d chars)", run_id, len(synthesis_doc))

    # ── Step 2: Macro Analyst ──────────────────────────────────────────────────
    analysis_context = (
        f"MACRO RESEARCH REQUEST\n"
        f"Topic: {topic}\n"
        f"Run ID: {run_id}\n\n"
        f"IMPORTANT SCOPE: Stay focused on the topic's primary geography and theme. "
        f"The US core macro data below is background context — include it only where a direct "
        f"cross-market transmission mechanism to the topic can be stated.\n\n"
        f"PRE-GATHERED MACRO DATA (background context — DO NOT re-fetch):\n"
        f"{_slice_macro_data(macro_data_dict, 'macro-analyst')}\n\n"
        f"THEMATIC SYNTHESIS DOCUMENT (Deep Research — expanded sources + synthesis narrative):\n"
        f"{synthesis_doc}\n\n"
        f"MACRO DATA AGENT OUTPUT (topic-specific data — for quantitative context):\n{data_output}\n\n"
        + (f"ENRICHED USER CONTEXT:\n{enriched_context_note}\n\n" if enriched_context_note else "")
        + f"Produce the 8-section macro research report (Sections 1–7 as specified, plus "
        f"Section 8 Literature Review synthesizing the academic sources in the validated package)."
    )
    logger.info("[%s] STEP 2: Macro Analyst (8-section research report — ~8-15 min)...", run_id)
    analysis_out = await _run_agent(
        macro_analyst, analysis_context, "macro-analyst", run_id,
        timeout_seconds=_MACRO_ANALYST_TIMEOUT, run_stats=run_stats,
    )

    # ── Step 3: Quant Modeler (Macro) ──────────────────────────────────────────
    # Sliced data: yields, FX, commodities, spreads, ECB, IMF — numerical data
    # for regressions. News and World Bank (lagged annual) excluded.
    quant_context = (
        f"MACRO QUANT ANALYSIS REQUEST\n"
        f"Topic: {topic}\n"
        f"Run ID: {run_id}\n\n"
        f"IMPORTANT: Identify the primary geography from the topic and the Macro Analyst's "
        f"output. Use geography-appropriate yield curve series, recession models, and "
        f"regression benchmarks — NOT US indicators unless the topic is explicitly US-focused.\n\n"
        f"PRE-GATHERED MACRO DATA (numerical — DO NOT re-fetch):\n"
        f"{_slice_macro_data(macro_data_dict, 'quant-modeler-macro')}\n\n"
        f"MACRO ANALYST OUTPUT (already synthesises all topic-specific data and sources):\n{analysis_out}\n\n"
        f"Produce geography-aware econometric models, yield curve analysis (using indicators "
        f"for the topic's geography), and source credibility evaluation."
    )
    # ── Step 3: Quant Modeler (Macro) + Signal Agent (parallel) ──────────────
    logger.info("[%s] STEP 3: Quant Modeler (macro) starting...", run_id)
    if report_mode == "both":
        logger.info("[%s] STEP 3b: Signal Agent also starting (report_mode='both')...", run_id)
        _signal_context = (
            f"SIGNAL ASSESSMENT REQUEST\n"
            f"Topic: {topic}\n"
            f"Report mode: {report_mode}\n\n"
            f"MACRO ANALYST OUTPUT:\n{analysis_out}\n\n"
            f"Assess conviction tier and produce the appropriate recommendation level."
        )
        quant_out, signal_raw = await asyncio.gather(
            _run_agent(
                quant_modeler_macro, quant_context, "quant-macro", run_id,
                timeout_seconds=_QUANT_MACRO_TIMEOUT, run_stats=run_stats,
            ),
            _run_agent(
                macro_signal_agent, _signal_context, "signal-agent", run_id,
                timeout_seconds=_SIGNAL_AGENT_TIMEOUT, run_stats=run_stats,
            ),
        )
        signal_parsed = _parse_signal_agent_output(signal_raw)
        logger.info("[%s] Signal Agent: tier=%d — %s", run_id, signal_parsed["tier"], signal_parsed["tier_rationale"])
    else:
        quant_out = await _run_agent(
            quant_modeler_macro, quant_context, "quant-macro", run_id,
            timeout_seconds=_QUANT_MACRO_TIMEOUT, run_stats=run_stats,
        )
        signal_parsed = {"tier": 3, "tier_rationale": "Research mode — no signal assessment.", "recommendation": "", "full_text": ""}
        logger.info("[%s] STEP 3b: Skipping Signal Agent (report_mode='%s')", run_id, report_mode)

    # Store signal tier on run_stats for meta block / debug report
    if run_stats is not None:
        run_stats.signal_tier = signal_parsed["tier"]          # dynamic attribute
        run_stats.signal_rationale = signal_parsed["tier_rationale"]  # dynamic attribute

    # ── Step 4: Macro Report Compiler ─────────────────────────────────────────
    _section5_mode = _get_section5_mode(report_mode, signal_parsed["tier"])
    # Sanitise placeholders before passing — raw [ERROR:] strings cause 0 output tokens.
    compile_context = (
        f"MACRO REPORT COMPILATION REQUEST\n"
        f"Topic: {topic}\n"
        f"Run ID: {run_id}\n\n"
        f"REPORT MODE: {report_mode}\n"
        f"SECTION 5 RENDERING MODE: {_section5_mode}\n\n"
        f"Assemble the following outputs into the final 8-section macro research report. "
        f"Apply the Section 5 rendering rule for '{_section5_mode}' as defined in your instructions.\n\n"
        f"--- MACRO ANALYST OUTPUT ---\n"
        f"{_clean_for_compiler('Macro Analyst', analysis_out)}\n\n"
        f"--- QUANT MODELER OUTPUT ---\n"
        f"{_clean_for_compiler('Quant Modeler', quant_out)}\n\n"
        f"--- SIGNAL AGENT OUTPUT ---\n"
        f"{_clean_for_compiler('Signal Agent', signal_parsed['full_text'])}\n\n"
        f"--- MACRO SOURCE VALIDATOR OUTPUT (for Source Log) ---\n"
        f"{_clean_for_compiler('Source Validator', source_validator_out)}\n"
    )
    logger.info("[%s] STEP 4: Macro Report Compiler (assembling 8-section report)...", run_id)
    compiled = await _run_agent(
        macro_report_compiler, compile_context, "macro-compiler", run_id, run_stats=run_stats,
    )

    # ── Step 5: Review loop ────────────────────────────────────────────────────
    review_notes_text = ""
    try:
        if _is_placeholder(compiled):
            logger.warning("[%s] macro compiled report is empty/placeholder — skipping review loop", run_id)
            review_notes_text = (
                f"\n\n---\n\n## Review Notes\n\n"
                f"*The review loop was skipped because the compiled report was empty or "
                f"contained only placeholder content (the macro report-compiler did not "
                f"return usable output). Check the debug report for which agents failed.*\n"
            )
        else:
            for pass_num in range(1, _MAX_REVIEW_PASSES + 1):
                # Phase 2E: run fact checker and review agent in parallel — they are independent
                logger.info("[%s] STEP 5: Review pass %d/%d — fact-checker + review-agent running in parallel...",
                            run_id, pass_num, _MAX_REVIEW_PASSES)
                _macro_review_msg = f"Review the following macro research report on '{topic}':\n\n{compiled}"
                fact_result, review_result = await asyncio.gather(
                    _run_agent(fact_checker,  _macro_review_msg, f"fact-checker-pass-{pass_num}",  run_id, run_stats=run_stats),
                    _run_agent(review_agent,  _macro_review_msg, f"review-agent-pass-{pass_num}",  run_id, run_stats=run_stats),
                )

                fact_passed = "PASS" in fact_result.upper()
                review_passed = "PASS" in review_result.upper()

                if fact_passed and review_passed:
                    logger.info("[%s] STEP 5: Review pass %d/%d PASSED ✓ — report complete",
                                run_id, pass_num, _MAX_REVIEW_PASSES)
                    break

                logger.info("[%s] STEP 5: Review pass %d/%d verdict — fact-checker: %s | review-agent: %s — re-compiling...",
                            run_id, pass_num, _MAX_REVIEW_PASSES,
                            "PASS" if fact_passed else "FAIL",
                            "PASS" if review_passed else "FAIL")
                if pass_num < _MAX_REVIEW_PASSES:
                    # Only include analyst outputs when compiled is empty/placeholder.
                    # If compiled is already a full report (> 1 000 chars), appending
                    # 8 000+ chars of analyst text inflates context and can push the
                    # model past its effective output range, causing a tiny stub output.
                    if _is_placeholder(compiled) or len(compiled) < 1_000:
                        _analyst_rebuild = (
                            f"NOTE: The report must retain all 8 sections including Section 8 "
                            f"(Literature Review). Restore it verbatim from the original analyst "
                            f"output below:\n"
                            f"--- ORIGINAL MACRO ANALYST OUTPUT ---\n"
                            f"{analysis_out[-8000:] if len(analysis_out) > 8000 else analysis_out}"
                        )
                        logger.info("[%s] Macro pass %d: compiled is placeholder — including analyst outputs for rebuild", run_id, pass_num)
                    else:
                        _analyst_rebuild = ""
                        logger.info("[%s] Macro pass %d: compiled is %d chars — omitting analyst outputs from revise context", run_id, pass_num, len(compiled))
                    revise_context = (
                        f"REVISION REQUEST — Pass {pass_num}\n"
                        f"Topic: {topic}\n\n"
                        f"FACT CHECKER FEEDBACK:\n{fact_result}\n\n"
                        f"REVIEW AGENT FEEDBACK:\n{review_result}\n\n"
                        f"CURRENT REPORT:\n{compiled}\n\n"
                        f"{_analyst_rebuild}"
                    )
                    new_compiled = await _run_agent(
                        macro_report_compiler, revise_context,
                        f"macro-compiler-pass-{pass_num}", run_id, run_stats=run_stats,
                    )
                    # Guard against tiny revision output replacing a good report
                    if _is_placeholder(new_compiled) or len(new_compiled) < 1_000:
                        logger.warning(
                            "[%s] Macro pass %d: compiler returned tiny output (%d chars) — keeping previous (%d chars)",
                            run_id, pass_num, len(new_compiled), len(compiled),
                        )
                        break
                    compiled = new_compiled
                else:
                    logger.info("[%s] STEP 5: Max review passes (%d) reached — appending Review Notes", run_id, _MAX_REVIEW_PASSES)
                    review_notes_text = (
                        f"\n\n---\n\n## Review Notes\n\n"
                        f"*This report reached the maximum number of review passes ({_MAX_REVIEW_PASSES}). "
                        f"The following issues were flagged but not fully resolved:*\n\n"
                        f"**Fact Checker (Pass {pass_num}):**\n{fact_result}\n\n"
                        f"**Review Agent (Pass {pass_num}):**\n{review_result}\n"
                    )
    except Exception as review_err:
        logger.error("[%s] Macro review loop error: %s — using unreviewed report", run_id, review_err)
        review_notes_text = (
            f"\n\n---\n\n## Review Notes\n\n"
            f"*The review loop encountered an error and could not complete: {review_err}. "
            f"This report has not been fully fact-checked or reviewed.*\n"
        )

    cost_section = format_cost_summary(run_stats) if run_stats is not None else ""
    return compiled, review_notes_text, cost_section


def _build_candlestick_block(ticker: str) -> str:
    """Fetch OHLC history, detect major drawdowns, and return a Markdown block with
    an inline SVG candlestick chart (drawdowns shaded + recovery times annotated)
    plus a summary table. Returns "" if data is unavailable. Blocking — call via the
    data executor.

    Twelve Data is preferred (outputsize up to 5000 daily bars → full history since
    IPO, so every major drawdown is captured); Polygon (2-year free tier) is the
    fallback. Deterministic — never relies on the LLM to paste chart output.

    Canadian tickers (".TO"/".V" suffix): Twelve Data is queried with the base
    symbol plus an explicit exchange parameter, and the Polygon fallback is
    skipped — Polygon is US-only, and a bare collision ticker (e.g. CNR) would
    silently chart a different US company.
    """
    bars: list[dict] = []
    _t = (ticker or "").strip().upper()
    base_ticker, cad_exchange = _t, None
    if _t.endswith(".TO"):
        base_ticker, cad_exchange = _t[:-3], "TSX"
    elif _t.endswith(".V"):
        # TODO(canada): confirm Twelve Data's venue name for TSX Venture
        # ("TSXV" assumed). On mismatch the call returns an error dict and the
        # chart is simply omitted — no wrong-company risk.
        base_ticker, cad_exchange = _t[:-2], "TSXV"
    try:
        if cad_exchange:
            td = get_daily_prices_twelve(base_ticker, days=5000, exchange=cad_exchange)
        else:
            td = get_daily_prices_twelve(ticker, days=5000)
        recs = td.get("records") or []
        if not td.get("error"):
            for r in recs:
                try:
                    bars.append({
                        "date": str(r["date"])[:10],
                        "o": float(r["open"]), "h": float(r["high"]),
                        "l": float(r["low"]), "c": float(r["close"]),
                    })
                except (KeyError, TypeError, ValueError):
                    continue
    except Exception as e:
        logger.warning("[candlestick] Twelve Data fetch failed for %s: %s", ticker, e)

    if len(bars) < 30 and cad_exchange:
        logger.warning("[candlestick] no Twelve Data bars for Canadian ticker %s — "
                       "skipping chart (Polygon fallback is US-only)", ticker)
        return ""

    if len(bars) < 30:
        try:
            pg = get_historical_ohlcv_polygon(ticker, timespan="day")
            res = pg.get("results") or []
            if not pg.get("error"):
                bars = []
                for b in res:
                    try:
                        bars.append({
                            "date": datetime.datetime.utcfromtimestamp(b["t"] / 1000).date().isoformat(),
                            "o": float(b["o"]), "h": float(b["h"]),
                            "l": float(b["l"]), "c": float(b["c"]),
                        })
                    except (KeyError, TypeError, ValueError):
                        continue
        except Exception as e:
            logger.warning("[candlestick] Polygon fetch failed for %s: %s", ticker, e)

    if len(bars) < 30:
        logger.warning("[candlestick] insufficient OHLC data for %s — skipping chart", ticker)
        return ""

    dates = [b["date"] for b in bars]
    closes = [b["c"] for b in bars]
    dds = detect_drawdowns(dates, closes, top_n=5, min_depth=0.08)
    svg = render_candlestick_svg(
        bars,
        title=f"{ticker.upper()}: Price Candlestick & Major Drawdowns",
        drawdowns=dds,
    )
    if not svg:
        return ""

    lines = ["", "### Price Candlestick & Major Drawdowns", "", svg, ""]
    if dds:
        lines += ["| Peak | Trough | Depth | Recovery |", "|---|---|---|---|"]
        for e in dds:
            rec = (f"{e['recovery_days']}d (underwater {e['underwater_days']}d)"
                   if e["recovered"] else "not yet recovered")
            lines.append(
                f"| {e['peak_date']} (${e['peak']:,.2f}) "
                f"| {e['trough_date']} (${e['trough']:,.2f}) "
                f"| {e['depth'] * 100:.1f}% | {rec} |"
            )
        lines.append("")
    else:
        lines += ["*No drawdown ≥ 8% over the available price history.*", ""]
    return "\n".join(lines)


def _inject_after_heading(md: str, heading_text: str, block: str) -> str:
    """Insert `block` immediately after the first Markdown heading whose text
    contains `heading_text`; if no such heading exists, append it at the end."""
    pat = re.compile(rf'^#{{1,6}}[ \t]+.*{re.escape(heading_text)}.*$', re.MULTILINE | re.IGNORECASE)
    m = pat.search(md)
    if not m:
        return md.rstrip() + "\n\n" + block + "\n"
    return md[:m.end()] + "\n\n" + block + "\n" + md[m.end():]


# ── Top-level pipeline runner ──────────────────────────────────────────────────

async def run_research_pipeline(topic: str, report_type: str, run_id: str,
                                user_context: str = "",
                                trade_signal: bool | None = None,
                                deep_dive: bool = False):
    """
    Entry point for background pipeline runs.
    Dispatches to the equity or macro pipeline and saves the result to GCS.
    Also saves a per-run debug report to gs://{bucket}/debug/{run_id}.md.
    """
    start_time = datetime.datetime.utcnow()
    run_metadata = {
        "run_id": run_id,
        "topic": topic,
        "report_type": report_type,
        "start_time": start_time.isoformat(),
        "status": "running",
    }

    # Create per-run stats tracker (used by debug report)
    run_stats = create_run_stats(run_id, topic, report_type)

    logger.info("[%s] ═══ PIPELINE START: %s for '%s' ═══", run_id, report_type.upper(), topic)
    if user_context:
        logger.info("[%s]     Additional context provided (%d chars)", run_id, len(user_context))

    try:
        if report_type == "equity":
            _compiled, _review_notes, _cost = await _run_equity_pipeline(
                topic, run_id, user_context=user_context, run_stats=run_stats
            )
        else:
            _compiled, _review_notes, _cost = await _run_macro_pipeline(
                topic, run_id,
                user_context=user_context,
                run_stats=run_stats,
                trade_signal=trade_signal,
                deep_dive=deep_dive,
            )

        # ── Build YAML front matter ────────────────────────────────────────────
        # The .md file gets the full LaTeX-compatible YAML header (used by
        # pandoc --pdf-engine=xelatex and save_latex_report).
        # The PDF path (pandoc → HTML → WeasyPrint) gets a minimal YAML header
        # — the LaTeX header-includes are silently ignored in HTML mode anyway,
        # and stripping them keeps the HTML output cleaner.
        _yaml_date = start_time.strftime("%Y-%m-%d")
        if report_type == "equity":
            # No em dashes anywhere in equity reports (professional format rule)
            _yaml_title = f"{topic.upper()} Equity Research Report"
        else:
            _yaml_title = topic.replace("-", " ").title() + " — Macro Research Report"

        # Full YAML header for the .md / .tex files (LaTeX-compatible).
        # header-includes must be a YAML list, not a literal block scalar (|).
        # Pandoc 3.x (Debian Bookworm) switched to HsYAML which is YAML-1.2
        # strict and rejects the block-scalar form with a "parse exception at
        # line 1, column 1" error.  Single-quoted YAML strings are used for
        # the LaTeX commands so that backslashes are treated as literals (YAML
        # double-quoted strings would interpret \t, \f, \r, \u, etc.).
        _yaml_title_escaped = _yaml_title.replace('"', '\\"')
        _yaml_lines = [
            "---",
            f'title: "{_yaml_title_escaped}"',
            f'date: "{_yaml_date}"',
            'geometry: "margin=1in, top=1.5in, bottom=1.2in"',
            'fontsize: "11pt"',
            'numbersections: true',
            'toc: true',
            'toc-depth: 3',
            'colorlinks: true',
            'linkcolor: "blue"',
            'urlcolor: "blue"',
            'header-includes:',
            r"  - '\usepackage{booktabs}'",
            r"  - '\usepackage{longtable}'",
            r"  - '\usepackage{array}'",
            r"  - '\usepackage{float}'",
            r"  - '\floatplacement{figure}{H}'",
            r"  - '\floatplacement{table}{H}'",
            r"  - '\usepackage{fancyhdr}'",
            r"  - '\pagestyle{fancy}'",
            r"  - '\fancyhf{}'",
            r"  - '\fancyhead[L]{\small AI Research Pipeline}'",
            r"  - '\fancyhead[R]{\small \thepage}'",
            r"  - '\renewcommand{\headrulewidth}{0.4pt}'",
            "---",
            "",
        ]
        _yaml_header = "\n".join(_yaml_lines) + "\n"

        # Minimal YAML header for the PDF path (pandoc → HTML → WeasyPrint).
        # Omits LaTeX header-includes and geometry (handled by _REPORT_CSS).
        _pdf_yaml_lines = [
            "---",
            f'title: "{_yaml_title_escaped}"',
            f'date: "{_yaml_date}"',
            'toc: true',
            'toc-depth: 2',
            'numbersections: true',
            "---",
            "",
        ]
        _pdf_yaml_header = "\n".join(_pdf_yaml_lines) + "\n"

        # ── Prepend run metadata block (topic, context, CP guidance) ──────────
        # Included in the .md file for traceability; excluded from the PDF so
        # the reader-facing report starts directly with the cover page.
        _meta_lines = [
            f"*Run ID: `{run_id}` · {report_type.capitalize()} report · "
            f"{datetime.datetime.utcnow().strftime('%Y-%m-%d')}*",
        ]
        # Add report mode metadata for macro reports
        if report_type == "macro":
            _report_mode = getattr(run_stats, "report_mode", "research")
            _mode_rationale = getattr(run_stats, "mode_rationale", "")
            _mode_display = "Research + Signal" if _report_mode == "both" else "Research"
            _meta_lines += [
                f"*Report mode: {_mode_display}*",
                f"*Mode rationale: {_mode_rationale}*",
            ]
        _meta_lines.append("")

        if user_context and user_context.strip().lower() not in ("", "none", "n/a"):
            _meta_lines += [
                "**Additional Context / Focus Areas:**",
                "",
                f"> {user_context.strip()}",
                "",
            ]
        _cp_output = (run_stats.context_processor_output.strip()
                      if run_stats and run_stats.context_processor_output else "")
        if _cp_output:
            _meta_lines += [
                "**Research Guidance (Context Processor):**",
                "",
            ]
            for _cp_line in _cp_output.splitlines():
                _meta_lines.append(f"> {_cp_line}" if _cp_line.strip() else ">")
            _meta_lines.append("")
        _meta_lines += ["---", ""]
        _meta_block = "\n".join(_meta_lines)

        # ── Strip any LLM-generated YAML front matter from compiled content ───
        # Compilers occasionally emit their own `---...---` block despite the
        # explicit instruction not to.  When our header is then prepended the
        # file starts with `---\n---` which HsYAML rejects at line 2, column 1,
        # causing pandoc to fail on all 3 retry attempts.  Strip defensively.
        #
        # IMPORTANT: only strip genuine YAML — check that the second line is a
        # YAML key (e.g. "title:", "date:").  A bare `---` horizontal rule at
        # the start of the report has an empty or heading second line; a broad
        # regex would non-greedily consume everything up to the next `---`
        # separator in the document, silently deleting large sections of text.
        _report_head = _compiled.split('\n', 2)
        if (
            _report_head[0].strip() == '---'
            and len(_report_head) > 1
            and re.match(r'^[a-zA-Z][\w-]*\s*:', _report_head[1])
        ):
            _yaml_close = re.search(r'\n---\s*(?:\n|$)', _compiled, flags=re.DOTALL)
            if _yaml_close:
                logger.warning(
                    "[%s] Stripped LLM-generated YAML front matter from final report "
                    "(%d chars removed)", run_id, _yaml_close.end()
                )
                _compiled = _compiled[_yaml_close.end():]

        # .md file: full YAML + metadata block + compiled + review notes + cost
        final_report = _yaml_header + _meta_block + _compiled + _review_notes + _cost

        # Candlestick + drawdown chart (equity only). Built deterministically in
        # Python (OHLC → SVG), injected into the PDF body after the Quantitative
        # Analysis section (legacy "Quant Appendix" heading as fallback) —
        # never relies on the LLM to paste it, so it can't be dropped like the
        # Unicode chart tools. Non-fatal: a data failure just omits the chart.
        _chart_block = ""
        if report_type == "equity":
            try:
                _chart_block = await asyncio.get_event_loop().run_in_executor(
                    _DATA_EXECUTOR, lambda: _build_candlestick_block(topic)
                )
            except Exception as _chart_err:
                logger.warning("[%s] candlestick chart failed (non-fatal): %s",
                               run_id, _chart_err)
        # The compiler titles the quant section "Quantitative Analysis" (8-section
        # professional format). "Quant Appendix" remains as a fallback for any
        # report compiled under the legacy structure; _inject_after_heading
        # appends at the end when neither heading exists.
        if _chart_block:
            if re.search(r'(?im)^#{1,6}[ \t]+.*Quantitative Analysis', _compiled):
                _pdf_compiled = _inject_after_heading(_compiled, "Quantitative Analysis", _chart_block)
            else:
                _pdf_compiled = _inject_after_heading(_compiled, "Quant Appendix", _chart_block)
        else:
            _pdf_compiled = _compiled

        # PDF: minimal YAML + compiled content + run-cost section (no meta block or
        # review notes). The token-cost table is reader-facing and requested in the
        # PDF; pipeline-internal metadata and review notes stay .md-only.
        _pdf_content = _pdf_yaml_header + _pdf_compiled + _cost

        identifier = topic.replace(" ", "-").replace("/", "-").lower()
        storage_result = save_report(
            content=final_report,
            report_type=report_type,
            identifier=identifier,
        )
        if not storage_result.get("saved"):
            raise RuntimeError(
                f"Failed to save report to GCS: {storage_result.get('error', 'unknown error')}"
            )
        gcs_uri = storage_result.get("gcs_uri", "")

        # ── Save LaTeX (.tex) + PDF versions in parallel ───────────────────────
        # Both run in the thread executor — pandoc and weasyprint are CPU-bound
        # and block the event loop. The two conversions are independent (LaTeX
        # uses final_report, PDF uses _pdf_content), so they run concurrently.
        # Signal progress so the polling UI shows "Generating PDF..." stage.
        loop = asyncio.get_event_loop()
        _update_status(run_id, "Step 6 — Generating PDF report…", 95)
        logger.info("[%s] STEP 6: Generating LaTeX + PDF in parallel (pandoc → weasyprint)...", run_id)

        latex_result, pdf_result = await asyncio.gather(
            loop.run_in_executor(
                _DATA_EXECUTOR, lambda: save_latex_report(
                    md_content=final_report,
                    report_type=report_type,
                    identifier=identifier,
                    timestamp=storage_result["timestamp"],
                )
            ),
            loop.run_in_executor(
                _DATA_EXECUTOR, lambda: save_pdf_report(
                    md_content=_pdf_content,
                    report_type=report_type,
                    identifier=identifier,
                    timestamp=storage_result["timestamp"],
                )
            ),
        )
        if latex_result.get("saved"):
            logger.info("[%s] LaTeX report saved to %s", run_id, latex_result["gcs_uri"])
        else:
            logger.warning("[%s] LaTeX save failed (non-fatal): %s", run_id, latex_result.get("error"))

        _pdf_path     = None
        _pdf_gcs_uri  = None
        if pdf_result.get("saved"):
            _pdf_path    = pdf_result["path"]
            _pdf_gcs_uri = pdf_result["gcs_uri"]
            logger.info("[%s] PDF report saved to %s (%d bytes)",
                        run_id, _pdf_gcs_uri, pdf_result.get("size_bytes", 0))
        else:
            _pdf_error = pdf_result.get("error", "unknown error")
            logger.error("[%s] PDF generation FAILED: %s", run_id, _pdf_error)
            # Surface the failure in the polling status so users see it
            _update_status(run_id, f"PDF generation failed: {_pdf_error[:120]}", 95,
                           extra={"pdf_error": _pdf_error})

        run_metadata.update({
            "status":       "completed",
            "end_time":     datetime.datetime.utcnow().isoformat(),
            "storage_path": gcs_uri,
            "pdf_path":     _pdf_path,
            "pdf_gcs_uri":  _pdf_gcs_uri,
            "md_gcs_uri":   gcs_uri,
        })
        _elapsed = (datetime.datetime.utcnow() - start_time).total_seconds()
        logger.info("[%s] Report saved to Cloud Storage: %s", run_id, gcs_uri)
        logger.info("[%s] ═══ PIPELINE COMPLETE: '%s' — %.0fs total (%.0f min) ═══",
                    run_id, topic, _elapsed, _elapsed / 60)

    except Exception as e:
        run_metadata.update({
            "status": "error",
            "error": str(e),
            "end_time": datetime.datetime.utcnow().isoformat(),
        })
        logger.error("[%s] Pipeline error: %s", run_id, e)
        raise  # Re-raise so the calling endpoint can detect the failure

    finally:
        try:
            save_run_metadata(run_metadata, run_id)
        except Exception as meta_err:
            logger.warning("[%s] Failed to save run metadata: %s", run_id, meta_err)

        # Save per-run debug report to GCS (best-effort — never blocks the pipeline)
        try:
            run_stats.pipeline_end = datetime.datetime.utcnow()
            debug_result = save_debug_report(run_stats, _BUCKET)
            if debug_result.get("saved"):
                logger.info("[%s] Debug report saved to %s", run_id, debug_result["gcs_uri"])
            else:
                logger.warning("[%s] Debug report not saved: %s", run_id, debug_result.get("error"))
        except Exception as debug_err:
            logger.warning("[%s] Failed to save debug report: %s", run_id, debug_err)

    return {
        "pdf_path":    run_metadata.get("pdf_path"),
        "pdf_gcs_uri": run_metadata.get("pdf_gcs_uri"),
        "md_gcs_uri":  run_metadata.get("md_gcs_uri"),
    }


# ── Routes ─────────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def serve_form():
    """Serve the research request web form."""
    return _load_web_form()


@app.get("/health")
async def health_check():
    """Health check endpoint — used by Cloud Run to verify the service is running."""
    return {"status": "healthy", "timestamp": datetime.datetime.utcnow().isoformat()}


@app.post("/research")
async def submit_research_request(request: Request, background_tasks: BackgroundTasks):
    """
    Accept a research request and immediately return a run_id.

    The pipeline runs as a background task — the HTTP connection is NOT held open.
    Poll GET /status/{run_id} to track progress and retrieve the result URL.

    Expected form data or JSON body:
      - topic:       Stock ticker (e.g., "AAPL") or macro topic
      - report_type: "equity" or "macro"
      - context:     Optional user guidance / focus areas
    """
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        body = await request.json()
    else:
        form = await request.form()
        body = dict(form)

    topic        = body.get("topic",       "").strip()
    report_type  = body.get("report_type", "equity").strip().lower()
    user_context = body.get("context",     "").strip()

    trade_signal_raw = body.get("trade_signal", None)
    if isinstance(trade_signal_raw, bool):
        trade_signal = trade_signal_raw
    elif isinstance(trade_signal_raw, str):
        trade_signal = trade_signal_raw.lower() == "true" if trade_signal_raw.lower() in ("true", "false") else None
    else:
        trade_signal = None

    deep_dive_raw = body.get("deep_dive", False)
    deep_dive = bool(deep_dive_raw) if isinstance(deep_dive_raw, bool) else str(deep_dive_raw).lower() == "true"

    if not topic:
        return JSONResponse(
            {"error": "Topic is required. Please enter a ticker symbol or research topic."},
            status_code=400,
        )
    if report_type not in ("equity", "macro"):
        return JSONResponse(
            {"error": "report_type must be 'equity' or 'macro'"},
            status_code=400,
        )

    _topic_key = f"{report_type}:{topic.lower()}"
    if _topic_key in _active_run_topics:
        # Find the existing run_id so the client can poll it
        existing = next(
            (v for v in _run_status.values()
             if v.get("topic_key") == _topic_key and v.get("status") == "running"),
            None,
        )
        return JSONResponse(
            {
                "status":   "duplicate",
                "message":  (
                    f"A {report_type} pipeline for '{topic}' is already running. "
                    f"Poll /status/{existing['run_id'] if existing else '...'} for progress."
                ),
                "run_id":   existing["run_id"] if existing else None,
            },
            status_code=409,
        )

    run_id = (
        f"{report_type}-{topic.replace(' ', '-').lower()}"
        f"-{datetime.datetime.utcnow().strftime('%Y%m%d-%H%M%S')}"
        f"-{str(uuid.uuid4())[:8]}"
    )

    # Register as active immediately (before background task starts)
    _active_run_topics.add(_topic_key)
    _run_status[run_id] = {
        "status":    "running",
        "stage":     "Starting pipeline…",
        "pct":       0,
        "run_id":    run_id,
        "topic":     topic,
        "topic_key": _topic_key,
        "report_type": report_type,
        "started_at":  datetime.datetime.utcnow().isoformat(),
    }
    _write_status_gcs(run_id, _run_status[run_id])

    background_tasks.add_task(
        _run_pipeline_background,
        topic=topic, report_type=report_type, run_id=run_id,
        user_context=user_context, trade_signal=trade_signal,
        deep_dive=deep_dive, topic_key=_topic_key,
    )

    return JSONResponse({
        "status":    "started",
        "message":   f"Pipeline started for '{topic}' ({report_type}). Poll /status/{run_id} for progress.",
        "run_id":    run_id,
        "poll_url":  f"/status/{run_id}",
        "topic":     topic,
        "report_type": report_type,
    })


async def _run_pipeline_background(
    topic: str, report_type: str, run_id: str,
    user_context: str, trade_signal, deep_dive: bool, topic_key: str,
) -> None:
    """
    Background coroutine: runs the full research pipeline and updates status.
    Never raises — all exceptions are caught and written to _run_status.
    """
    try:
        pipeline_result = await asyncio.wait_for(
            run_research_pipeline(
                topic=topic, report_type=report_type, run_id=run_id,
                user_context=user_context, trade_signal=trade_signal, deep_dive=deep_dive,
            ),
            timeout=3600,
        )
        # run_research_pipeline returns a dict with pdf_path, pdf_gcs_uri, md_gcs_uri
        _pdf_path    = pipeline_result.get("pdf_path")    if isinstance(pipeline_result, dict) else pipeline_result
        _pdf_gcs_uri = pipeline_result.get("pdf_gcs_uri") if isinstance(pipeline_result, dict) else None
        _md_gcs_uri  = pipeline_result.get("md_gcs_uri")  if isinstance(pipeline_result, dict) else None

        result = {
            "status":         "complete",
            "stage":          "Done",
            "pct":            100,
            "run_id":         run_id,
            "topic":          topic,
            "report_type":    report_type,
            "storage_bucket": _BUCKET,
            "message":        f"Report for '{topic}' saved to gs://{_BUCKET}/.",
        }
        if _pdf_path:
            result["pdf_url"] = f"/download/{_pdf_path}"
        if _pdf_gcs_uri:
            result["pdf_gcs_uri"] = _pdf_gcs_uri
        if _md_gcs_uri:
            result["md_gcs_uri"] = _md_gcs_uri
        _run_status[run_id] = result
        _write_status_gcs(run_id, result)
        logger.info("[%s] Background pipeline complete — status written to GCS", run_id)

    except asyncio.TimeoutError:
        err = {
            "status":  "error",
            "stage":   "Timed out",
            "pct":     99,
            "run_id":  run_id,
            "message": f"Pipeline for '{topic}' exceeded the 1-hour hard limit.",
        }
        _run_status[run_id] = err
        _write_status_gcs(run_id, err)
        logger.warning("[%s] HARD TIMEOUT in background pipeline", run_id)

    except Exception as exc:
        err = {
            "status":  "error",
            "stage":   "Failed",
            "pct":     0,
            "run_id":  run_id,
            "message": f"Pipeline failed: {exc}",
        }
        _run_status[run_id] = err
        _write_status_gcs(run_id, err)
        logger.error("[%s] Background pipeline error: %s", run_id, exc)

    finally:
        _active_run_topics.discard(topic_key)


@app.get("/status/{run_id}")
async def get_run_status(run_id: str):
    """
    Poll this endpoint for pipeline progress.
    Returns JSON with keys: status, stage, pct, run_id, [pdf_url], [message].

    status values:
      "running"  — pipeline is in progress; check stage + pct for detail
      "complete" — done; pdf_url is available for download
      "error"    — pipeline failed; message has details
      "not_found"— run_id is unknown (wrong ID or result expired)
    """
    # 1. Check in-memory first (same instance — fastest)
    if run_id in _run_status:
        return JSONResponse(_run_status[run_id])

    # 2. Check GCS (handles cross-instance case or server restart)
    gcs_status = _read_status_gcs(run_id)
    if gcs_status:
        _run_status[run_id] = gcs_status  # cache locally
        return JSONResponse(gcs_status)

    # 3. Unknown run_id
    return JSONResponse(
        {"status": "not_found", "run_id": run_id,
         "message": "Run ID not found. It may have expired or the ID is incorrect."},
        status_code=404,
    )


@app.post("/scheduled")
async def run_scheduled_analyses():
    """
    Triggered by Cloud Scheduler for automated runs.
    Runs analysis on all tickers and macro topics in config.yaml.
    Blocks until all pipelines complete (Cloud Run stays alive).
    """
    scheduled = CONFIG.get("scheduled_runs", {})
    equity_tickers = scheduled.get("equity_tickers", []) or []
    # Canadian (TSX/TSXV) tickers run through the same equity pipeline —
    # detect_exchange() routes them to the Canadian data sources.
    canadian_tickers = scheduled.get("canadian_tickers", []) or []
    macro_topics = scheduled.get("macro_topics", []) or []

    results = []
    timestamp = datetime.datetime.utcnow().strftime("%Y%m%d-%H%M%S")

    for ticker in list(equity_tickers) + list(canadian_tickers):
        run_id = f"equity-{ticker.lower()}-scheduled-{timestamp}"
        try:
            await asyncio.wait_for(
                run_research_pipeline(topic=ticker, report_type="equity", run_id=run_id),
                timeout=3600,
            )
            results.append({"topic": ticker, "type": "equity", "run_id": run_id, "status": "complete"})
        except asyncio.TimeoutError:
            logger.warning("[%s] HARD TIMEOUT: scheduled equity pipeline exceeded 1 hour", run_id)
            results.append({"topic": ticker, "type": "equity", "run_id": run_id, "status": "timeout"})
        except Exception as e:
            logger.error("[%s] Scheduled equity pipeline failed: %s", run_id, e)
            results.append({"topic": ticker, "type": "equity", "run_id": run_id, "status": "error", "error": str(e)})

    for topic in macro_topics:
        run_id = f"macro-{topic.replace(' ', '-').lower()}-scheduled-{timestamp}"
        try:
            await asyncio.wait_for(
                run_research_pipeline(topic=topic, report_type="macro", run_id=run_id),
                timeout=3600,
            )
            results.append({"topic": topic, "type": "macro", "run_id": run_id, "status": "complete"})
        except asyncio.TimeoutError:
            logger.warning("[%s] HARD TIMEOUT: scheduled macro pipeline exceeded 1 hour", run_id)
            results.append({"topic": topic, "type": "macro", "run_id": run_id, "status": "timeout"})
        except Exception as e:
            logger.error("[%s] Scheduled macro pipeline failed: %s", run_id, e)
            results.append({"topic": topic, "type": "macro", "run_id": run_id, "status": "error", "error": str(e)})

    return JSONResponse({
        "status": "complete",
        "results": results,
        "message": (
            f"Completed {len(results)} scheduled research runs. "
            f"Reports saved to gs://{_BUCKET}/."
        ),
    })


@app.get("/download/{path:path}")
async def download_report(path: str):
    """Stream a report file from GCS as a browser download. Supports .pdf and .md."""
    from fastapi.responses import Response as _Response
    from google.cloud import storage as _gcs
    try:
        _client = _gcs.Client()
        _blob = _client.bucket(_BUCKET).blob(path)
        _data = _blob.download_as_bytes()
        _filename = path.split("/")[-1]
        _ctype = "application/pdf" if path.endswith(".pdf") else "text/markdown"
        return _Response(
            content=_data,
            media_type=_ctype,
            headers={"Content-Disposition": f'attachment; filename="{_filename}"'},
        )
    except Exception as e:
        return JSONResponse({"error": f"Report not found: {e}"}, status_code=404)


@app.get("/reports")
async def list_past_reports(report_type: Optional[str] = None, limit: int = 20):
    """
    List past research reports saved in Cloud Storage.

    Query parameters:
      - report_type: Filter by "equity" or "macro" (optional)
      - limit: Maximum number of results (default: 20)
    """
    reports = list_reports(report_type=report_type, limit=limit)
    return JSONResponse({"reports": reports, "count": len(reports)})


# ── Entry point (for local testing) ───────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    print("Starting FinResearchAgent locally...")
    print("Open http://localhost:8080 in your browser to submit research requests.")
    uvicorn.run(app, host="0.0.0.0", port=8080, reload=False)
